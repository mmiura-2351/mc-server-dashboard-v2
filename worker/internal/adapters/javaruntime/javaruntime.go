// Package javaruntime maps a Minecraft version to the required Java major
// version(s) via the legacy compatibility table (FR-EXE-5, ARCHITECTURE.md
// Section 7.3). The container driver resolves a base image by this bracket logic.
//
// The version→Java mapping follows the legacy reference
// (https://github.com/mmiura-2351/mc-server-dashboard-api/blob/master/docs/app/JAVA_COMPATIBILITY.md).
package javaruntime

import (
	"fmt"
	"regexp"
	"slices"
	"strconv"
	"strings"
)

// brackets is the version→Java table, most-preferred major first: each bracket
// covers the Minecraft versions up to newest that the bracket before it does not.
// The legacy mapping pins a single Java major per bracket except 1.7.10-1.16.5,
// which prefers 8 with an 11 fallback. The API holds the same table to refuse a
// plugin jar that no major here would load; both are pinned to
// proto/contract/java_runtime.json.
var brackets = []struct {
	newest version
	majors []int
}{
	{version{1, 7, 9}, []int{7}},
	{version{1, 16, 5}, []int{8, 11}},
	{version{1, 17, 1}, []int{16}},
	{version{1, 20, 4}, []int{17}},
	{version{1, 21, 11}, []int{21}},
}

// newerMajors is the policy for a Minecraft version newer than every bracket:
// Java 25, the most recent Java we know about, since new MC releases generally
// require the latest Java. The table is the authoritative list and is extended
// as Mojang publishes new Java requirements.
var newerMajors = []int{25}

// MajorsFor returns the acceptable Java major versions for a Minecraft version,
// most-preferred first. It is exported so the container driver can resolve a
// base image by this bracket logic.
func MajorsFor(mcVersion string) ([]int, error) {
	v, err := parseVersion(mcVersion)
	if err != nil {
		return nil, err
	}
	for _, b := range brackets {
		if v.atMost(b.newest.major, b.newest.minor, b.newest.patch) {
			return slices.Clone(b.majors), nil
		}
	}
	return slices.Clone(newerMajors), nil
}

// version is a parsed major.minor.patch Minecraft version; missing components are
// zero (e.g. "1.17" → {1,17,0}).
type version struct {
	major, minor, patch int
}

// atMost reports whether v <= the given major.minor.patch, comparing
// lexicographically.
func (v version) atMost(major, minor, patch int) bool {
	if v.major != major {
		return v.major < major
	}
	if v.minor != minor {
		return v.minor < minor
	}
	return v.patch <= patch
}

// preRelease matches the suffix of a pre-release or release candidate, in each
// spelling a catalog lists: Mojang's ids as Paper lists them ("1.13-pre7",
// "1.21.9-rc1", "26.3-rc-3", "26.4-pre-3") and Forge's "1.7.10_pre4".
var preRelease = regexp.MustCompile(`[-_](?:pre|rc)-?[0-9]+$`)

// parseVersion parses up to three dot-separated numeric components. A
// pre-release or release candidate parses as the release it precedes:
// "1.13-pre7" as 1.13. A version with no parseable leading number is an
// error.
func parseVersion(s string) (version, error) {
	parts := strings.Split(preRelease.ReplaceAllString(strings.TrimSpace(s), ""), ".")
	nums := make([]int, 3)
	for i := 0; i < 3 && i < len(parts); i++ {
		n, err := strconv.Atoi(parts[i])
		if err != nil {
			return version{}, fmt.Errorf("javaruntime: unparseable Minecraft version %q: %w", s, err)
		}
		nums[i] = n
	}
	return version{major: nums[0], minor: nums[1], patch: nums[2]}, nil
}
