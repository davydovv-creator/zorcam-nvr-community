// Package webrtc adds Zorcam's local, renewable WHEP endpoint to go2rtc.
package webrtc

import (
	"crypto/rand"
	"encoding/hex"
	"io"
	"net"
	"net/http"
	"sync"
	"time"

	"github.com/AlexxIT/go2rtc/internal/streams"
	"github.com/AlexxIT/go2rtc/pkg/core"
	rtc "github.com/AlexxIT/go2rtc/pkg/webrtc"
	pion "github.com/pion/webrtc/v4"
)

const leaseTTL = 15 * time.Second
const leaseHeader = "X-Zorcam-Lease"

type viewerLease struct {
	closePeer func()
	until     time.Time
	timer     *time.Timer
}
type leaseBook struct {
	mu     sync.Mutex
	active map[string]*viewerLease
}

func newLeaseBook() *leaseBook {
	return &leaseBook{active: make(map[string]*viewerLease)}
}

func (b *leaseBook) add(closePeer func()) string {
	var random [32]byte
	rand.Read(random[:])
	id := hex.EncodeToString(random[:])
	b.mu.Lock()
	defer b.mu.Unlock()
	l := &viewerLease{closePeer: closePeer, until: time.Now().Add(leaseTTL)}
	b.active[id] = l
	l.timer = time.AfterFunc(leaseTTL, func() { b.change(id, checkDeadline) })
	return id
}

type leaseOperation int

const (
	checkDeadline leaseOperation = iota
	renew
	revoke
	disconnected
)

// A late PATCH cannot resurrect an expired lease, even if its timer has not run yet.
// Pion callbacks can arrive during Close; never hold the registry lock across it.
func (b *leaseBook) change(id string, op leaseOperation) bool {
	b.mu.Lock()
	l := b.active[id]
	if l == nil {
		b.mu.Unlock()
		return false
	}
	now := time.Now()
	valid := now.Before(l.until)
	if valid && (op == checkDeadline || op == renew) {
		if op == renew {
			l.until = now.Add(leaseTTL)
		}
		// An old timer may already be waiting for this lock. It checks the new deadline.
		l.timer.Reset(l.until.Sub(now))
		b.mu.Unlock()
		return true
	}
	delete(b.active, id)
	l.timer.Stop()
	b.mu.Unlock()
	if op != disconnected {
		l.closePeer()
	}
	return valid
}

func (b *leaseBook) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	host, _, err := net.SplitHostPort(r.RemoteAddr)
	if err != nil || host != "127.0.0.1" || r.Host != "127.0.0.1:1984" || r.Header.Get("Origin") != "" {
		w.WriteHeader(http.StatusForbidden)
		return
	}
	switch r.Method {
	case http.MethodPost:
		b.open(w, r)
	case http.MethodPatch, http.MethodDelete:
		op := renew
		if r.Method == http.MethodDelete {
			op = revoke
		}
		ids := r.Header.Values(leaseHeader)
		if len(ids) != 1 || len(ids[0]) != 64 || !b.change(ids[0], op) {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		w.WriteHeader(http.StatusNoContent)
	default:
		w.WriteHeader(http.StatusMethodNotAllowed)
	}
}

func (b *leaseBook) open(w http.ResponseWriter, r *http.Request) {
	if r.Header.Get("Content-Type") != MimeSDP {
		w.WriteHeader(http.StatusUnsupportedMediaType)
		return
	}
	// Only configured streams. No src URL creation, WHIP publishers, or backchannels.
	stream := streams.Get(r.URL.Query().Get("src"))
	if stream == nil {
		w.WriteHeader(http.StatusNotFound)
		return
	}
	offer, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 65536))
	if err != nil || len(offer) == 0 {
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	pc, err := PeerConnection(false)
	if err != nil {
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}
	conn := rtc.NewConn(pc)
	conn.Mode = core.ModePassiveConsumer
	conn.FormatName = "webrtc/whep"
	conn.Protocol = "http"
	if err := conn.SetOffer(string(offer)); err != nil || !IsConsumer(conn) {
		_ = conn.Close()
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	for _, media := range conn.Medias {
		if media.Direction != core.DirectionSendonly {
			_ = conn.Close()
			w.WriteHeader(http.StatusBadRequest)
			return
		}
	}
	if err := stream.AddConsumer(conn); err != nil {
		_ = conn.Close()
		w.WriteHeader(http.StatusBadGateway)
		return
	}
	id := b.add(func() { _ = conn.Close() })
	conn.Listen(func(event any) {
		if state, ok := event.(pion.PeerConnectionState); ok && state == pion.PeerConnectionStateClosed {
			b.change(id, disconnected)
			stream.RemoveConsumer(conn)
		}
	})
	answer, err := conn.GetCompleteAnswer(GetCandidates(), FilterCandidate)
	if err != nil || r.Context().Err() != nil || !b.change(id, renew) {
		b.change(id, revoke)
		w.WriteHeader(http.StatusBadGateway)
		return
	}
	w.Header().Set("Content-Type", MimeSDP)
	w.Header().Set(leaseHeader, id)
	w.WriteHeader(http.StatusCreated)
	if _, err = io.WriteString(w, answer); err != nil {
		b.change(id, revoke)
	}
}
