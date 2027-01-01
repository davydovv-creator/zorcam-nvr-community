//go:build go1.25

package webrtc

import (
	"fmt"
	"net"
	"net/http/httptest"
	"regexp"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/AlexxIT/go2rtc/internal/streams"
	"github.com/AlexxIT/go2rtc/pkg/core"
	rtc "github.com/AlexxIT/go2rtc/pkg/webrtc"
	"github.com/pion/ice/v4"
	"github.com/pion/rtp"
	pion "github.com/pion/webrtc/v4"
)

// [SPEC-005 AC-3] The peer must close without the browser or gallery cooperating.
func zrCall(b *leaseBook, method, token, body string) *httptest.ResponseRecorder {
	path := "/api/zorcam/whep"
	if method == "POST" {
		path += "?src=lease_test"
	}
	r := httptest.NewRequest(method, path, strings.NewReader(body))
	r.RemoteAddr = "127.0.0.1:21150"
	r.Host = "127.0.0.1:1984"
	if token != "" {
		r.Header.Set("X-Zorcam-Lease", token)
	}
	if method == "POST" {
		r.Header.Set("Content-Type", "application/sdp")
	}
	w := httptest.NewRecorder()
	b.ServeHTTP(w, r)
	return w
}

func TestZorcamLeaseExpiry(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		b := newLeaseBook()
		var a, c atomic.Int32
		first := b.add(func() { a.Add(1) })
		other := b.add(func() { c.Add(1) })
		time.Sleep(10 * time.Second)
		if zrCall(b, "PATCH", first, "").Code != 204 {
			t.Fatal("renewal refused")
		}
		time.Sleep(6 * time.Second)
		synctest.Wait()
		if a.Load() != 0 || c.Load() != 1 {
			t.Fatal("wrong peer expired")
		}
		if zrCall(b, "PATCH", other, "").Code != 404 {
			t.Fatal("renewed an expired lease")
		}
		time.Sleep(10 * time.Second)
		synctest.Wait()
		if a.Load() != 1 || len(b.active) != 0 {
			t.Fatal("renewed peer outlived TTL")
		}
	})
}

func TestZorcamLeaseConcurrentDelete(t *testing.T) {
	b := newLeaseBook()
	var closed atomic.Int32
	id := b.add(func() { closed.Add(1) })
	var wg sync.WaitGroup
	for i := 0; i < 32; i++ {
		wg.Go(func() { zrCall(b, "PATCH", id, ""); zrCall(b, "DELETE", id, "") })
	}
	wg.Wait()
	if closed.Load() != 1 || zrCall(b, "PATCH", id, "").Code != 404 {
		t.Fatal("revocation not final")
	}
	if zrCall(b, "DELETE", "bad", "").Code != 404 {
		t.Fatal("bad token accepted")
	}
}

func TestZorcamLeaseLocalOnly(t *testing.T) {
	b := newLeaseBook()
	for _, test := range []struct{ remote, host, origin string }{
		{"192.0.2.1:1234", "127.0.0.1:1984", ""},
		{"127.0.0.1:1234", "localhost.example:1984", ""},
		{"127.0.0.1:1234", "127.0.0.1:1984", "https://example.org"},
	} {
		req := httptest.NewRequest("POST", "/api/zorcam/whep?src=lease_test", nil)
		req.RemoteAddr = test.remote
		req.Host = test.host
		req.Header.Set("Origin", test.origin)
		w := httptest.NewRecorder()
		b.ServeHTTP(w, req)
		if w.Code != 403 {
			t.Errorf("unexpected status %d", w.Code)
		}
	}
}

type zrSource struct{ core.Connection }

func (s *zrSource) Start() error { return nil }

// Two real Pion receivers on loopback share one synthetic media track.
func TestZorcamPeers(t *testing.T) {
	t.Run("H264", func(t *testing.T) { checkPeerIsolation(t, pion.RTPCodecTypeVideo) })
	t.Run("Opus", func(t *testing.T) { checkPeerIsolation(t, pion.RTPCodecTypeAudio) })
}
func checkPeerIsolation(t *testing.T, kind pion.RTPCodecType) {
	var settings pion.SettingEngine
	settings.SetIncludeLoopbackCandidate(true)
	settings.SetIPFilter(func(ip net.IP) bool { return ip.String() == "127.0.0.1" })
	settings.SetNetworkTypes([]pion.NetworkType{pion.NetworkTypeUDP4})
	settings.SetICEMulticastDNSMode(ice.MulticastDNSModeDisabled)
	mediaEngine := new(pion.MediaEngine)
	if err := rtc.RegisterDefaultCodecs(mediaEngine); err != nil {
		t.Fatal(err)
	}
	api := pion.NewAPI(pion.WithSettingEngine(settings), pion.WithMediaEngine(mediaEngine))
	prev := PeerConnection
	defer func() { PeerConnection = prev }()
	PeerConnection = func(bool) (*pion.PeerConnection, error) { return api.NewPeerConnection(pion.Configuration{}) }
	stream, err := streams.New("lease_test")
	if err != nil {
		t.Fatal(err)
	}
	defer streams.Delete("lease_test")
	src := new(zrSource)
	codec := &core.Codec{Name: core.CodecOpus, ClockRate: 48000, Channels: 2, PayloadType: 111}
	payload := []byte{0xf8, 0xff, 0xfe}
	if kind == pion.RTPCodecTypeVideo {
		codec = &core.Codec{Name: core.CodecH264, ClockRate: 90000, PayloadType: 96}
		payload = []byte{0x41, 0x9a, 0x20, 0xff}
	}
	media := &core.Media{Kind: kind.String(), Direction: core.DirectionRecvonly, Codecs: []*core.Codec{codec}}
	src.Medias = []*core.Media{media}
	track, err := src.GetTrack(media, codec)
	if err != nil {
		t.Fatal(err)
	}
	stream.AddProducer(src)
	defer stream.RemoveProducer(src)
	b := newLeaseBook()
	if zrCall(b, "POST", "", "bogus").Code == 201 || len(b.active) != 0 {
		t.Fatal("invalid offer allocated a lease")
	}
	var clients [2]*pion.PeerConnection
	var ids [2]string
	var packets [2]atomic.Int32
	for i := range clients {
		pc, err := PeerConnection(false)
		if err != nil {
			t.Fatal(err)
		}
		clients[i] = pc
		defer pc.Close()
		pc.OnTrack(func(tr *pion.TrackRemote, _ *pion.RTPReceiver) {
			for {
				if _, _, err := tr.ReadRTP(); err != nil {
					return
				}
				packets[i].Add(1)
			}
		})
		if _, err := pc.AddTransceiverFromKind(kind, pion.RTPTransceiverInit{Direction: pion.RTPTransceiverDirectionRecvonly}); err != nil {
			t.Fatal(err)
		}
		offer, err := pc.CreateOffer(nil)
		if err != nil {
			t.Fatal(err)
		}
		done := pion.GatheringCompletePromise(pc)
		if err = pc.SetLocalDescription(offer); err != nil {
			t.Fatal(err)
		}
		select {
		case <-done:
		case <-time.After(5 * time.Second):
			t.Fatal("ICE gathering timeout")
		}
		res := zrCall(b, "POST", "", pc.LocalDescription().SDP)
		ids[i] = res.Header().Get("X-Zorcam-Lease")
		if res.Code != 201 || !regexp.MustCompile("^[a-f0-9]{64}$").MatchString(ids[i]) || res.Header().Get("Content-Type") != "application/sdp" {
			t.Fatalf("invalid response %d", res.Code)
		}
		defer zrCall(b, "DELETE", ids[i], "")
		if err = pc.SetRemoteDescription(pion.SessionDescription{Type: pion.SDPTypeAnswer, SDP: res.Body.String()}); err != nil {
			t.Fatal(err)
		}
	}
	var seq uint16
	send := func() {
		seq++
		header := rtp.Header{Version: 2, PayloadType: codec.PayloadType, SSRC: 99, Marker: true,
			SequenceNumber: seq, Timestamp: uint32(seq) * (codec.ClockRate / 50)}
		track.Input(&rtp.Packet{Header: header, Payload: payload})
		time.Sleep(20 * time.Millisecond)
	}
	for i := 0; i < 200 && (packets[0].Load() < 3 || packets[1].Load() < 3); i++ {
		send()
	}
	counts := func() string { return fmt.Sprintf("packets %d/%d", packets[0].Load(), packets[1].Load()) }
	if packets[0].Load() < 3 || packets[1].Load() < 3 {
		t.Fatal(counts())
	}
	if zrCall(b, "DELETE", ids[0], "").Code != 204 || zrCall(b, "PATCH", ids[1], "").Code != 204 {
		t.Fatal("peer control failed")
	}
	time.Sleep(200 * time.Millisecond)
	a, c := packets[0].Load(), packets[1].Load()
	for range 20 {
		send()
	}
	if packets[0].Load() != a || packets[1].Load() <= c {
		t.Fatal(counts())
	}
}
