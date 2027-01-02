package mc

import (
	"errors"
	"io"
	"testing"
)

// At the end of its slice the reader reports io.EOF, which is what ends the
// parse of a packet body that stops before its fields do. Without it ReadByte
// indexes past the slice and panics, and io.ReadFull loops forever on a Read
// that returns (0, nil).
func TestByteSliceReaderEndsWithEOF(t *testing.T) {
	r := newByteSliceReader([]byte{0x01})
	if n, err := r.Read(make([]byte, 4)); n != 1 || err != nil {
		t.Fatalf("first Read = (%d, %v), want (1, nil)", n, err)
	}
	if n, err := r.Read(make([]byte, 4)); n != 0 || !errors.Is(err, io.EOF) {
		t.Errorf("Read at the end = (%d, %v), want (0, EOF)", n, err)
	}
	if _, err := r.ReadByte(); !errors.Is(err, io.EOF) {
		t.Errorf("ReadByte at the end = %v, want EOF", err)
	}
}
