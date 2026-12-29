#!/usr/bin/env bash
#
# release_tag.sh: the release tag logic (docs/dev/RELEASING.md Section 4.3).
#
#   release_tag.sh check <tag>
#     Fails unless <tag> is a release tag (vX.Y.Z or vX.Y.Z-rc.N, no leading
#     zeros) above every other release tag, and a final tag is on the commit of
#     its version's highest rc, when it has one. It reads the tags of the
#     checkout, <tag> among them, so it needs every tag fetched. On success it
#     prints, for $GITHUB_OUTPUT:
#       prerelease=true|false
#       notes_start=<tag>
#     <tag> there is the tag the generated notes start from: the previous final
#     release for a final tag, the highest lower tag for an rc. It is empty when
#     no final release lies below <tag>, for an rc too: the notes since the
#     first commit are too long for a release body, so the body is then the
#     annotated tag's message.
#
#   release_tag.sh next-version <previous-release> [<labels-file>]
#     Prints the version the next release takes after <previous-release>, a
#     0.x final release: MINOR goes up when a PR merged since then carries
#     `breaking`, PATCH otherwise. <labels-file> holds one line per merged PR,
#     its labels separated by spaces. Without it, the PRs are those whose
#     squash commits lie in <previous-release>..origin/main (run `git fetch
#     origin` first), and their labels are read through `gh api`. A commit
#     there whose subject ends without "(#N)" stops it with no version.
#
# Exit code: 0 = success, 1 = refused (the reason is on stderr), 2 = usage.
set -euo pipefail

semver_re='^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-rc\.(0|[1-9][0-9]*))?$'

# Strict SemVer "greater than": returns 0 if $1 > $2. Needed because `sort -V`
# orders a pre-release ABOVE its release (v0.2.0-rc.1 after v0.2.0), the
# opposite of SemVer. Inputs are validated release tags.
semver_gt() {
  local a="${1#v}" b="${2#v}"
  local a_base="${a%%-*}" b_base="${b%%-*}" a_pre="" b_pre=""
  [[ "$a" == *-* ]] && a_pre="${a#*-}"
  [[ "$b" == *-* ]] && b_pre="${b#*-}"
  local a1 a2 a3 b1 b2 b3
  IFS=. read -r a1 a2 a3 <<< "$a_base"
  IFS=. read -r b1 b2 b3 <<< "$b_base"
  if (( a1 != b1 )); then (( a1 > b1 )); return; fi
  if (( a2 != b2 )); then (( a2 > b2 )); return; fi
  if (( a3 != b3 )); then (( a3 > b3 )); return; fi
  # Equal base: a release outranks any pre-release of it.
  if [[ -z "$a_pre" && -n "$b_pre" ]]; then return 0; fi
  if [[ -n "$a_pre" && -z "$b_pre" ]]; then return 1; fi
  if [[ -z "$a_pre" && -z "$b_pre" ]]; then return 1; fi
  (( ${a_pre#rc.} > ${b_pre#rc.} ))
}

check() {
  local tag="$1" tags previous="" previous_final="" t commit rc_commit
  if [[ ! "$tag" =~ $semver_re ]]; then
    echo "::error::Tag '${tag}' is not a valid release tag. Expected vX.Y.Z or vX.Y.Z-rc.N (see docs/dev/RELEASING.md Section 2)." >&2
    exit 1
  fi
  tags="$(git tag --list 'v*')"

  # Highest existing well-formed release tag other than this one, and the
  # highest final release among them.
  while IFS= read -r t; do
    [[ "$t" =~ $semver_re && "$t" != "$tag" ]] || continue
    if [[ -z "$previous" ]] || semver_gt "$t" "$previous"; then
      previous="$t"
    fi
    if [[ "$t" != *-rc.* ]] && { [[ -z "$previous_final" ]] || semver_gt "$t" "$previous_final"; }; then
      previous_final="$t"
    fi
  done <<< "$tags"

  if [[ -z "$previous" ]]; then
    echo "No previous release tag; '${tag}' is the first release." >&2
  elif ! semver_gt "$tag" "$previous"; then
    echo "::error::Tag '${tag}' is not greater than the latest release tag '${previous}'." >&2
    exit 1
  else
    echo "Previous release tag: ${previous} -> releasing ${tag}." >&2
  fi

  # Nothing sorts between a final tag and its highest rc, so an rc of the same
  # version is $previous.
  if [[ "$previous" == "${tag}-rc."* ]]; then
    commit="$(git rev-parse --verify "${tag}^{commit}")"
    rc_commit="$(git rev-parse --verify "${previous}^{commit}")"
    if [[ "$commit" != "$rc_commit" ]]; then
      echo "::error::Tag '${tag}' is on ${commit}, and its release candidate '${previous}' is on ${rc_commit}. A final tag goes on its candidate's commit (see docs/dev/RELEASING.md Sections 4.3 and 5)." >&2
      exit 1
    fi
  fi

  # The tag is above every other one, so its "highest lower tag" is $previous.
  if [[ "$tag" == *-rc.* ]]; then
    echo "prerelease=true"
    echo "notes_start=${previous_final:+$previous}"
  else
    echo "prerelease=false"
    echo "notes_start=${previous_final}"
  fi
}

next_version() {
  local previous="$1" labels="" commits commit prs="" n minor patch
  if [[ ! "$previous" =~ ^v0\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]; then
    echo "next-version: '${previous}' is not a 0.x final release tag (v0.Y.Z); the version rule covers 0.x only (docs/dev/RELEASING.md Section 4.3)." >&2
    exit 1
  fi
  minor="${BASH_REMATCH[1]}"
  patch="${BASH_REMATCH[2]}"
  if (( $# > 1 )); then
    labels="$(cat "$2")"
  else
    # A squash commit's subject ends with its PR number: "Title (#N)". A commit
    # without one could hide a `breaking` PR, so it stops the proposal.
    commits="$(git log --first-parent --format='%h %s' "${previous}..origin/main")"
    while IFS= read -r commit; do
      [[ -n "$commit" ]] || continue
      if [[ "$commit" =~ \(#([0-9]+)\)$ ]]; then
        prs+=" ${BASH_REMATCH[1]}"
      else
        echo "next-version: commit ${commit} names no PR \"(#N)\" in its subject, so its labels cannot be read. Find its PR and decide the version by hand." >&2
        exit 1
      fi
    done <<< "$commits"
    for n in $prs; do
      labels+="$(gh api "repos/{owner}/{repo}/pulls/${n}" --jq '[.labels[].name] | join(" ")')"$'\n'
    done
  fi

  if grep -qE '(^|[[:space:]])breaking([[:space:]]|$)' <<< "$labels"; then
    echo "v0.$((minor + 1)).0"
  else
    echo "v0.${minor}.$((patch + 1))"
  fi
}

usage() {
  echo "usage: $0 check <tag>" >&2
  echo "       $0 next-version <previous-release> [<labels-file>]" >&2
  exit 2
}

case "${1:-}" in
  check)
    (( $# == 2 )) || usage
    shift
    check "$@"
    ;;
  next-version)
    (( $# >= 2 && $# <= 3 )) || usage
    shift
    next_version "$@"
    ;;
  *)
    usage
    ;;
esac
