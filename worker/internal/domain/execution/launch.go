package execution

import (
	"errors"
	"fmt"
)

// ForgeInstallLogRelpath is the working-dir-relative path the supervised Forge
// installer's combined output is written to, so an operator can read it through
// the files API. It lives under logs/ alongside the server's own
// logs.
const ForgeInstallLogRelpath = "logs/forge-install.log"

// ForgeInstallLogMaxBytes bounds the install log at ForgeInstallLogRelpath.
// The files API refuses a file past its read cap
// (instancemanager.MaxFileBytes; a test there pins the relation), so a log any
// larger could not be read at all.
const ForgeInstallLogMaxBytes = 3 * 1024 * 1024

// forgeArgsfileGlob matches the Forge launcher's generated unix args file under
// the working set. Forge writes it to a version-stamped directory, so the
// version segment is globbed and the single match is expected at launch time.
const forgeArgsfileGlob = "libraries/net/minecraftforge/forge/*/unix_args.txt"

// neoforgeArgsfileGlob matches the args file NeoForge's installer generates, in a
// directory stamped with the NeoForge version as Forge's is.
const neoforgeArgsfileGlob = "libraries/net/neoforged/neoforge/*/unix_args.txt"

// forgeUserJVMArgs is the optional user JVM args file the Forge launch reads
// before the generated args file; Forge ships it next to the server on install.
const forgeUserJVMArgs = "user_jvm_args.txt"

// ForgeInstalledMarker is the working-dir-relative file that records a completed
// Forge install. The driver writes it once an installer exited 0
// and left something to launch, and removes it before any installer runs, so a
// failed or interrupted install never has it. Only with it present does the
// planning read an args file or a legacy jar as installed: without it, either can
// be what an unfinished install left (a failed attempt's survivor, an installer
// stopped mid-install, a final snapshot of one). It lives in the working set so it
// rides the snapshot and the hydrate with the install it describes.
//
// Its content is the fingerprint of the installer that made the install,
// so an install made by another installer than the one at hand, such as
// the one a Forge update replaces, does not count as installed either.
const ForgeInstalledMarker = ".mcsd_forge_installed"

// ErrForgeArgsfileAmbiguous is returned when more than one Forge args file
// matches the glob in a working set: the launch cannot pick one deterministically
// (a corrupt / double-installed working set). The driver surfaces it as a start
// failure rather than guessing.
var ErrForgeArgsfileAmbiguous = errors.New("execution: multiple Forge args files found")

// ErrLegacyForgeJarAmbiguous is returned when more than one legacy Forge launch
// jar (forge-*.jar) is found in the working set root after install: the launch
// cannot pick one deterministically.
var ErrLegacyForgeJarAmbiguous = errors.New("execution: multiple legacy Forge jars found")

// legacyForgeJarGlob matches the legacy Forge universal/launch jar in the
// working set root. Legacy Forge installers (MC <=1.16.x) produce a
// forge-<mc_version>-<forge_version>.jar instead of unix_args.txt.
//
// Safety: the glob does not match the installer jar because the API always
// saves the installer as "server.jar" (api/.../lifecycle.py _DEFAULT_JAR_RELPATH).
// If the API ever preserves the upstream filename (forge-*-installer.jar), the
// caller must exclude spec.JarRelpath from the matches.
const legacyForgeJarGlob = "forge-*.jar"

// LaunchPlan describes how to launch (or first install) a server, resolved from
// the spec and the working set's current contents. When NeedsInstall
// is true the driver runs InstallArgs to completion, then resolves the launch of
// what the install left (ForgeInstalledLaunch); otherwise LaunchArgs launches the
// server directly.
type LaunchPlan struct {
	// NeedsInstall is true when no completed Forge install is recorded, another
	// installer made the recorded one, or it left nothing to launch, so the
	// supervised installer must run first.
	NeedsInstall bool
	// InstallArgs is the JVM argument vector (after the java binary) for the
	// supervised Forge installer: `[heap] -jar <jar> --installServer`. Set only
	// when NeedsInstall is true.
	InstallArgs []string
	// InstallerFingerprint is the fingerprint of the installer InstallArgs runs,
	// which the driver records in ForgeInstalledMarker once the install completed.
	// Set only when NeedsInstall is true, and empty when the working set holds no
	// installer to fingerprint.
	InstallerFingerprint string
	// LaunchArgs is the JVM argument vector (after the java binary) for the server
	// launch. Set only when NeedsInstall is false.
	LaunchArgs []string
}

// PathResolver is everything the launch planning learns about a working set, and
// how the working set's paths are spelled on the launch command line. The
// planning itself does no file I/O: the driver supplies these and answers them
// from the host working dir.
//
// Exists and Files see only the working set itself: an entry counts only if it is
// a regular file reached from the working-set root without following a symbolic
// link at any component, the last one included. The working set is written by
// code the operator does not control, so a link — or a directory, FIFO or device
// where a file is expected — is the same as nothing there.
type PathResolver struct {
	// Resolve maps a slash-separated working-dir-relative path to the driver's
	// command-line path: the in-container path for the container driver.
	Resolve func(relpath string) string
	// Exists reports whether the working-dir-relative path is such a regular file.
	Exists func(relpath string) bool
	// Files returns the working-dir-relative slash paths of the regular files
	// matching the slash-separated path.Match pattern, in no particular order.
	Files func(pattern string) ([]string, error)
	// Read returns the content of such a regular file of at most maxBytes bytes.
	// ok is false when there is none, it is larger, or it cannot be read.
	Read func(relpath string, maxBytes int) (data []byte, ok bool)
	// Fingerprint returns the hex SHA-256 digest of such a regular file's
	// content. ok is false when there is none or it cannot be read.
	Fingerprint func(relpath string) (digest string, ok bool)
}

// BuildLaunchPlan resolves how to launch the server described by spec, given a
// PathResolver that answers for the working set and maps its paths onto the
// driver's command line. For LaunchModeJar it returns the
// JAR launch. For a mode that RunsInstaller it launches a recorded install of the
// installer at hand (ForgeInstalledMarker) through what that install left
// (ForgeInstalledLaunch), and otherwise returns NeedsInstall with the installer
// args; an ambiguous install output is an error.
func BuildLaunchPlan(spec InstanceSpec, paths PathResolver) (LaunchPlan, error) {
	if spec.LaunchMode.RunsInstaller() {
		return forgePlan(spec, paths)
	}
	return LaunchPlan{LaunchArgs: jarLaunchArgs(spec, paths.Resolve(spec.JarRelpath))}, nil
}

// forgePlan builds the Forge launch plan: the launch of a recorded install that
// left something to launch, the installer step otherwise.
//
// The record counts only when it names the installer at spec.JarRelpath:
// an install another installer made, a record written before records
// named one included, reinstalls. With no installer there to compare, the
// recorded install launches, since there is nothing to install from.
func forgePlan(spec InstanceSpec, paths PathResolver) (LaunchPlan, error) {
	installer, haveInstaller := paths.Fingerprint(spec.JarRelpath)
	if paths.Exists(ForgeInstalledMarker) && (!haveInstaller || recordNames(paths, installer)) {
		launchArgs, found, err := ForgeInstalledLaunch(spec, paths)
		if err != nil {
			return LaunchPlan{}, err
		}
		if found {
			return LaunchPlan{LaunchArgs: launchArgs}, nil
		}
	}
	return LaunchPlan{
		NeedsInstall:         true,
		InstallArgs:          forgeInstallArgs(spec, paths.Resolve(spec.JarRelpath)),
		InstallerFingerprint: installer,
	}, nil
}

// recordNames reports whether the record of a completed install holds exactly
// the installer fingerprint.
func recordNames(paths PathResolver, fingerprint string) bool {
	record, ok := paths.Read(ForgeInstalledMarker, len(fingerprint))
	return ok && string(record) == fingerprint
}

// ForgeInstalledLaunch resolves the launch of what a Forge or NeoForge install
// (spec.LaunchMode) left in the working set: the args-file launch when exactly one
// args file of that loader is present, otherwise, for Forge only, the legacy jar
// launch when exactly one legacy jar is (Forge for MC <=1.16.x).
// found is false when neither is present; more than one of either is an error. It
// does not ask whether the install completed: the driver calls it once an
// installer exited 0, and BuildLaunchPlan only with the install recorded.
func ForgeInstalledLaunch(spec InstanceSpec, paths PathResolver) (launchArgs []string, found bool, err error) {
	argsfileGlob, hasLegacyJar := installOutputs(spec.LaunchMode)
	rel, found, err := resolveForgeArgsfile(paths, argsfileGlob)
	if err != nil {
		return nil, false, err
	}
	if found {
		jvmArgsPath := ""
		if paths.Exists(forgeUserJVMArgs) {
			jvmArgsPath = paths.Resolve(forgeUserJVMArgs)
		}
		return forgeLaunchArgs(spec, jvmArgsPath, paths.Resolve(rel)), true, nil
	}
	if !hasLegacyJar {
		return nil, false, nil
	}
	rel, found, err = ResolveLegacyForgeJar(paths)
	if err != nil || !found {
		return nil, false, err
	}
	return jarLaunchArgs(spec, paths.Resolve(rel)), true, nil
}

// heapHeadroomMB returns the memory (MiB) to reserve below the memory LIMIT for
// JVM off-heap + native overhead (metaspace, thread stacks, code cache, GC
// structures, direct/mapped buffers), so the derived heap plus that overhead
// stays under the ceiling and the kernel/Docker does not
// OOM-kill the process. The reserve is max(20% of the limit, 256 MiB): the 20%
// scales with the heap (off-heap/native cost grows with workload and heap size),
// while the 256 MiB floor covers the fixed JVM base for a small server where 20%
// would be too thin. (The API floors the limit at 512 MiB, so the derived
// heap is comfortably positive for any accepted limit.)
func heapHeadroomMB(limitMB uint32) uint32 {
	headroom := limitMB / 5
	if headroom < 256 {
		headroom = 256
	}
	return headroom
}

// heapArgs derives the JVM heap (-Xms/-Xmx) from the spec's memory LIMIT, or nil
// when unset (limit 0 -> the driver/JVM picks a default).
// -Xmx is the limit minus headroom (see heapHeadroomMB); -Xms is pinned equal to
// -Xmx so the JVM commits its full heap up front rather than growing under load,
// which keeps a long-running server's footprint predictable against the ceiling.
// A limit so small that the headroom would consume the whole heap yields no flags
// (the JVM default is safer than a non-positive -Xmx).
func heapArgs(spec InstanceSpec) []string {
	if spec.MemoryLimitMB == 0 {
		return nil
	}
	headroom := heapHeadroomMB(spec.MemoryLimitMB)
	if headroom >= spec.MemoryLimitMB {
		return nil
	}
	heap := fmt.Sprintf("%dM", spec.MemoryLimitMB-headroom)
	return []string{"-Xms" + heap, "-Xmx" + heap}
}

// jarLaunchArgs builds the JAR launch: `[heap] -jar <jarPath> nogui`.
func jarLaunchArgs(spec InstanceSpec, jarPath string) []string {
	args := heapArgs(spec)
	return append(args, "-jar", jarPath, "nogui")
}

// forgeInstallArgs builds the supervised Forge installer:
// `[heap] -jar <jarPath> --installServer`.
func forgeInstallArgs(spec InstanceSpec, jarPath string) []string {
	args := heapArgs(spec)
	return append(args, "-jar", jarPath, "--installServer")
}

// forgeLaunchArgs builds the Forge args-file launch:
// `@user_jvm_args.txt [heap] @<argsfile> nogui`. The user JVM args file is
// included only when present so a working set without it still launches.
// The heap follows the user file because the JVM takes the last of a repeated
// heap flag, so a heap size the file sets gives way to the one derived from
// the memory limit. It stays before the args file, whose main class ends the
// JVM options.
func forgeLaunchArgs(spec InstanceSpec, jvmArgsPath, argsPath string) []string {
	var args []string
	if jvmArgsPath != "" {
		args = append(args, "@"+jvmArgsPath)
	}
	args = append(args, heapArgs(spec)...)
	return append(args, "@"+argsPath, "nogui")
}

// ResolveLegacyForgeJar looks for a legacy Forge launch jar (forge-*.jar) in
// the working set root. Legacy Forge installers (MC <=1.16.x) produce this jar
// instead of unix_args.txt. Returns the working-dir-relative slash path when
// exactly one match exists. Returns ("", false, nil) when none is found, and
// ErrLegacyForgeJarAmbiguous when multiple matches exist.
func ResolveLegacyForgeJar(paths PathResolver) (relpath string, found bool, err error) {
	matches, err := paths.Files(legacyForgeJarGlob)
	if err != nil {
		return "", false, fmt.Errorf("execution: find legacy Forge jar: %w", err)
	}
	switch len(matches) {
	case 0:
		return "", false, nil
	case 1:
		return matches[0], true, nil
	default:
		return "", false, fmt.Errorf("%w: %d matching %s", ErrLegacyForgeJarAmbiguous, len(matches), legacyForgeJarGlob)
	}
}

// ForgeInstallArtifactGlobs returns the working-dir-relative slash patterns of
// the outputs an install of the mode's loader leaves behind, which the driver
// removes before a (re-)install so it starts from a clean slate:
// the generated args files, and for Forge the legacy launch jars in the working
// set root. A NeoForge reinstall so removes the args file of the build it
// replaces. None matches the installer jar (always server.jar) or
// user_jvm_args.txt.
func ForgeInstallArtifactGlobs(mode LaunchMode) []string {
	argsfileGlob, hasLegacyJar := installOutputs(mode)
	if !hasLegacyJar {
		return []string{argsfileGlob}
	}
	return []string{argsfileGlob, legacyForgeJarGlob}
}

// installOutputs returns what an install of the mode's loader leaves to launch:
// the glob of its args file, and whether it may leave a legacy launch jar
// instead (Forge only). It is a fixed table on the mode, never read from the
// working set.
func installOutputs(mode LaunchMode) (argsfileGlob string, hasLegacyJar bool) {
	switch mode {
	case LaunchModeNeoForgeArgsfile:
		return neoforgeArgsfileGlob, false
	default:
		return forgeArgsfileGlob, true
	}
}

// resolveForgeArgsfile looks for the args file matching glob in the working set,
// reporting whether exactly one match exists. It returns ("", false, nil) when no
// match exists (install needed), the single match's working-dir-relative slash
// path with found=true when exactly one exists, and ErrForgeArgsfileAmbiguous
// when more than one matches.
func resolveForgeArgsfile(paths PathResolver, glob string) (relpath string, found bool, err error) {
	matches, err := paths.Files(glob)
	if err != nil {
		return "", false, fmt.Errorf("execution: find Forge args file: %w", err)
	}
	switch len(matches) {
	case 0:
		return "", false, nil
	case 1:
		return matches[0], true, nil
	default:
		return "", false, fmt.Errorf("%w: %d under %s", ErrForgeArgsfileAmbiguous, len(matches), glob)
	}
}
