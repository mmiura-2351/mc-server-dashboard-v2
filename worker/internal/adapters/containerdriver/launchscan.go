package containerdriver

import (
	"regexp"
	"strconv"
	"strings"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/execution"
)

// What a server launched on a Java too old for it prints before it exits (issue
// #3283), as read off real vanilla, Paper and Forge servers on older runtimes.
// Each form is the report the JVM, or the server's own launcher, gives up with:
//
//   - The Java 9+ launcher cannot load the main class (vanilla):
//     "Error: LinkageError occurred while loading main class net.minecraft.bundler.Main"
//     then "\tjava.lang.UnsupportedClassVersionError: ... (class file version 65.0) ...".
//   - An uncaught exception ends a thread (vanilla on Java 8, Paper 1.21.x, Forge
//     1.20.1 on Java 16): "Exception in thread "main" java.lang.UnsupportedClassVersionError: ..."
//     or "Exception in thread "ServerMain" ...", the error on that line or on a
//     "Caused by: java.lang.UnsupportedClassVersionError: ..." line of its trace.
//   - The module system cannot start (Forge 1.20.1 on Java 11):
//     "Error occurred during initialization of boot layer", then
//     "java.lang.module.FindException: ..." and
//     "Caused by: java.lang.module.InvalidModuleDescriptorException: Unsupported major.minor version 60.0".
//   - Paper's launcher checks the runtime itself (Paper on Java 8 and 11, Paper
//     26.x on Java 21): "Minecraft 1.19 requires running the server with Java 17
//     or above. ..." or "Minecraft 26.1 and newer requires running the server with
//     Java 25 or above. ...".
//
// The error's name alone is not evidence: a Paper plugin built for a newer Java
// logs "org.bukkit.plugin.InvalidPluginException: java.lang.UnsupportedClassVersionError: ..."
// and "Caused by: java.lang.UnsupportedClassVersionError: ..." under a logger
// line, and the server goes on to start. So the error counts only inside one of
// the reports above, and only for a server that never reported it had started.
var (
	// jvmReportHeaders open a report the JVM prints as it gives up.
	jvmReportHeaders = []string{
		`Exception in thread "`,
		"Error: LinkageError occurred while loading main class ",
		"Error occurred during initialization of boot layer",
	}
	// runtimeTooOldMarkers, inside such a report, say the runtime refused a class
	// or module as too new for it.
	runtimeTooOldMarkers = []string{
		"java.lang.UnsupportedClassVersionError",
		"java.lang.module.InvalidModuleDescriptorException: Unsupported major.minor version",
	}
	// paperJavaCheck is Paper's launcher refusing the runtime. The Java it names
	// is not taken as the requirement: Paper 1.21.4 says "Java 17 or above" and
	// then needs Java 21.
	paperJavaCheck = regexp.MustCompile(`^Minecraft .+ requires running the server with Java \d+ or above`)
	// classFileVersion is the version of the class the runtime refused, which
	// names the Java it needs: class file version N is Java N-44.
	classFileVersion = regexp.MustCompile(`class file version (\d+)\.\d+`)
)

// launchOutputScan watches a launch container's output, line by line, for one of
// the reports above. It keeps a flag per stream and the Java the report names,
// never the output itself.
type launchOutputScan struct {
	// inReport is, per stream, whether the last line was part of a JVM report.
	inReport [2]bool
	// javaIncompatible is set by the first report that says the runtime is too
	// old; requiredJava is the Java its refused class needs, 0 when it names none.
	javaIncompatible bool
	requiredJava     int
}

func (s *launchOutputScan) observe(line string, stream execution.LogStream) {
	if s.javaIncompatible {
		return
	}
	in := &s.inReport[0]
	if stream == execution.LogStreamStderr {
		in = &s.inReport[1]
	}
	switch {
	case hasAnyPrefix(line, jvmReportHeaders):
		*in = true
	case *in && hasAnyPrefix(line, []string{"\t", "Caused by: ", "java."}):
		// A stack frame, a cause, or the exception the boot-layer report names.
	default:
		*in = false
		s.javaIncompatible = paperJavaCheck.MatchString(line)
		return
	}
	for _, marker := range runtimeTooOldMarkers {
		if !strings.Contains(line, marker) {
			continue
		}
		s.javaIncompatible = true
		if m := classFileVersion.FindStringSubmatch(line); m != nil {
			if n, err := strconv.Atoi(m[1]); err == nil && n > 44 {
				s.requiredJava = n - 44
			}
		}
		return
	}
}

func hasAnyPrefix(line string, prefixes []string) bool {
	for _, p := range prefixes {
		if strings.HasPrefix(line, p) {
			return true
		}
	}
	return false
}

// launchLogSink feeds each line of a launch container's output to the launch
// scan on its way into the pump.
type launchLogSink struct {
	scan *launchOutputScan
	pump *execution.LogPump
}

func (s launchLogSink) Emit(line string, stream execution.LogStream) {
	s.scan.observe(line, stream)
	s.pump.Emit(line, stream)
}
