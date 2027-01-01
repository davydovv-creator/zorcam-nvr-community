package core

// A receiver must not hold its mutex across downstream callbacks. Copy the
// viewer list on changes only, and use an immutable snapshot for each packet.
func (n *Node) viewerSnapshot() []*Node {
	n.mu.Lock()
	defer n.mu.Unlock()
	return n.childs
}

func (n *Node) withoutViewer(i int) []*Node {
	next := make([]*Node, 0, len(n.childs)-1)
	next = append(next, n.childs[:i]...)
	return append(next, n.childs[i+1:]...)
}
