// Package application holds the Worker's use cases, in its subpackages. Within the
// Worker, each use case depends only on the domain layer (Ports and types) and the
// shared helpers outside the layers (internal/nofollow, internal/javaproperties),
// and receives the Ports it needs as arguments; it must not import adapters, the
// edge, or any framework (see docs/app/ARCHITECTURE.md Section 2).
package application
