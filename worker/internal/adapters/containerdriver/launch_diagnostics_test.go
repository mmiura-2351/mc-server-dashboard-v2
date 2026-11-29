package containerdriver

import (
	"bytes"
	"context"
	"io"
	"strings"
	"testing"
	"time"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/execution"
)

// The outputs below are what real servers printed when launched in a container
// on a Java too old for them (issue #3283), stack frames shortened. Each part is
// one frame on the stream the line came on.

const genericCrashDetail = "container exited unexpectedly"

// startCrashing starts a server whose container prints output and then exits
// unbidden with code, and returns its crash.
func startCrashing(t *testing.T, docker *fakeDocker, spec execution.InstanceSpec, code int64, output ...[]byte) execution.StatusEvent {
	t.Helper()
	docker.logBody = bytes.NewReader(bytes.Join(output, nil))
	inst, err := newTestDriver(docker, nil, nil).Start(context.Background(), spec)
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	docker.exit(code, nil)
	ev := drainToEvent(t, inst.Events(), execution.StateCrashed)
	drainClosed(inst.Events())
	return ev
}

const serverReady = `[12:00:03] [Server thread/INFO]: Done (3.210s)! For help, type "help"` + "\n"

// A server the selected Java runtime refuses crashes with the Java-incompatible
// reason, naming the Minecraft version and image the runtime was selected for,
// and the Java the refused class needs when the JVM's report gives its class
// file version. Paper exits 0 on it, which is still the same crash.
func TestLaunchOnTooOldJavaCrashesAsJavaIncompatible(t *testing.T) {
	cases := []struct {
		name   string
		code   int64
		output [][]byte
		needs  string
	}{
		{"vanilla 1.21.4 on Java 17", 1, [][]byte{frame(dockerStreamStderr,
			"Error: LinkageError occurred while loading main class net.minecraft.bundler.Main\n"+
				"\tjava.lang.UnsupportedClassVersionError: net/minecraft/bundler/Main has been compiled by a more recent version "+
				"of the Java Runtime (class file version 65.0), this version of the Java Runtime only recognizes class file versions up to 61.0\n")},
			"Java 21 or newer"},
		{"vanilla 1.21.4 on Java 8", 1, [][]byte{frame(dockerStreamStderr,
			"Error: A JNI error has occurred, please check your installation and try again\n"+
				`Exception in thread "main" java.lang.UnsupportedClassVersionError: net/minecraft/bundler/Main has been compiled by a more recent version `+
				"of the Java Runtime (class file version 65.0), this version of the Java Runtime only recognizes class file versions up to 52.0\n"+
				"\tat java.lang.ClassLoader.defineClass1(Native Method)\n"+
				"\tat sun.launcher.LauncherHelper.checkAndLoadMain(LauncherHelper.java:621)\n")},
			"Java 21 or newer"},
		{"Paper 1.21.4 on Java 17, exit 0", 0, [][]byte{
			frame(dockerStreamStdout, "Applying patches\nStarting org.bukkit.craftbukkit.Main\n"),
			frame(dockerStreamStderr,
				`Exception in thread "ServerMain" java.lang.UnsupportedClassVersionError: org/bukkit/craftbukkit/Main has been compiled by a more recent version `+
					"of the Java Runtime (class file version 65.0), this version of the Java Runtime only recognizes class file versions up to 61.0\n"+
					"\tat java.base/java.lang.ClassLoader.defineClass1(Native Method)\n"+
					"\tat io.papermc.paperclip.Paperclip.lambda$main$0(Paperclip.java:38)\n"+
					"\tat java.base/java.lang.Thread.run(Unknown Source)\n")},
			"Java 21 or newer"},
		{"Forge 1.20.1 on Java 16", 1, [][]byte{
			frame(dockerStreamStdout,
				"2026-11-29 01:01:14,888 main WARN Advanced terminal features are not available in this environment\n"+
					"\x1b[32m[01:01:14] [main/INFO] [cp.mo.mo.Launcher/MODLAUNCHER]: ModLauncher 10.0.9+10.0.9+main.dcd20f30 starting: java version 16.0.2\n"),
			frame(dockerStreamStderr,
				`Exception in thread "main" java.util.ServiceConfigurationError: cpw.mods.modlauncher.api.ILaunchHandlerService: `+
					"Unable to load net.minecraftforge.fml.loading.targets.FMLClientLaunchHandler\n"+
					"\tat java.base/java.util.ServiceLoader.fail(ServiceLoader.java:582)\n"+
					"\tat cpw.mods.bootstraplauncher@1.1.2/cpw.mods.bootstraplauncher.BootstrapLauncher.main(BootstrapLauncher.java:141)\n"),
			// A line on the other stream does not end the report.
			frame(dockerStreamStdout, "\x1b[mForge\n"),
			frame(dockerStreamStderr,
				"Caused by: java.lang.UnsupportedClassVersionError: net/minecraftforge/fml/loading/targets/FMLClientLaunchHandler has been compiled "+
					"by a more recent version of the Java Runtime (class file version 61.0), this version of the Java Runtime only recognizes class file versions up to 60.0\n"+
					"\tat java.base/java.lang.ClassLoader.defineClass1(Native Method)\n"+
					"\t... 14 more\n")},
			"Java 17 or newer"},
		{"Forge 1.20.1 on Java 11", 1, [][]byte{frame(dockerStreamStdout,
			"Error occurred during initialization of boot layer\n"+
				"java.lang.module.FindException: Error reading module: libraries/cpw/mods/bootstraplauncher/1.1.2/bootstraplauncher-1.1.2.jar\n"+
				"Caused by: java.lang.module.InvalidModuleDescriptorException: Unsupported major.minor version 60.0\n")},
			"a newer Java"},
		// Paper's launcher names a Java that is not what the server needs: 1.21.4
		// says 17 and then needs 21. So no Java is named from it.
		{"Paper 1.21.4 on Java 11", 1, [][]byte{frame(dockerStreamStderr,
			"Minecraft 1.19 requires running the server with Java 17 or above. Download Java 17 (or above) from https://adoptium.net/\n")},
			"a newer Java"},
		{"Paper 26.3 on Java 21", 1, [][]byte{frame(dockerStreamStderr,
			"Minecraft 26.1 and newer requires running the server with Java 25 or above. "+
				"For information on how to update Java, see https://docs.papermc.io/misc/java-install\n")},
			"a newer Java"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			ev := startCrashing(t, newFakeDocker(), spec(), tc.code, tc.output...)
			if ev.CrashReason != execution.CrashReasonJavaIncompatible {
				t.Fatalf("crash reason = %q, want java incompatible (detail %q)", ev.CrashReason, ev.Detail)
			}
			want := "server cannot run on the Java runtime selected for Minecraft 1.21 (image eclipse-temurin:21-jre): it needs " + tc.needs
			if ev.Detail != want {
				t.Fatalf("crash detail = %q, want %q", ev.Detail, want)
			}
		})
	}
}

// A container the kernel OOM-killed crashes with the out-of-memory reason and a
// detail naming the memory limit, whether it was still starting or had long
// started.
func TestLaunchOOMKilledCrashesAsOutOfMemory(t *testing.T) {
	for name, output := range map[string][]byte{
		"while starting":   nil,
		"after it started": frame(dockerStreamStdout, serverReady),
	} {
		t.Run(name, func(t *testing.T) {
			docker := newFakeDocker()
			docker.inspectInfo = ContainerInfo{ID: "container-1", OOMKilled: true, ExitCode: 137}
			s := spec()
			s.MemoryLimitMB = 1024

			ev := startCrashing(t, docker, s, 137, output)
			if ev.CrashReason != execution.CrashReasonOutOfMemory {
				t.Fatalf("crash reason = %q, want out of memory (detail %q)", ev.CrashReason, ev.Detail)
			}
			if !strings.Contains(ev.Detail, "ran out of memory") || !strings.Contains(ev.Detail, "1024 MiB") {
				t.Fatalf("crash detail = %q, want it to name the out-of-memory kill and the 1024 MiB limit", ev.Detail)
			}
		})
	}
}

// Every other crash keeps the generic reason and detail, including output that
// names the class-version error outside a report the JVM died with.
func TestLaunchCrashWithoutEvidenceStaysGeneric(t *testing.T) {
	cases := []struct {
		name   string
		code   int64
		output [][]byte
	}{
		{"exit 137 without the daemon's OOM record", 137, nil},
		// What Paper 1.21.4 on Java 21 logged for a plugin built for Java 25; the
		// real server went on to start, this one crashes before it does.
		{"a plugin built for a newer Java", 1, [][]byte{frame(dockerStreamStdout,
			"[00:45:57 ERROR]: [ModernPluginLoadingStrategy] Could not load plugin 'probe3283.jar' in folder 'plugins'\n"+
				"org.bukkit.plugin.InvalidPluginException: java.lang.UnsupportedClassVersionError: p/P has been compiled by a more recent version "+
				"of the Java Runtime (class file version 69.0), this version of the Java Runtime only recognizes class file versions up to 65.0\n"+
				"\tat org.bukkit.plugin.java.JavaPluginLoader.loadPlugin(JavaPluginLoader.java:155) ~[paper-api-1.21.4-R0.1-SNAPSHOT.jar:?]\n"+
				"Caused by: java.lang.UnsupportedClassVersionError: p/P has been compiled by a more recent version "+
				"of the Java Runtime (class file version 69.0), this version of the Java Runtime only recognizes class file versions up to 65.0\n"+
				"\tat java.base/java.lang.ClassLoader.defineClass1(Native Method) ~[?:?]\n")}},
		{"Paper's remapper refusing a plugin", 1, [][]byte{frame(dockerStreamStdout,
			"[00:44:38 ERROR]: [PluginRemapper] Encountered exception remapping plugins\n"+
				"java.util.concurrent.CompletionException: java.lang.RuntimeException: Failed to remap plugin jar 'plugins/probe3283.jar'\n"+
				"Caused by: java.lang.IllegalArgumentException: Unsupported class file major version 69\n")}},
		{"a report after the server started", 1, [][]byte{
			frame(dockerStreamStdout, serverReady),
			frame(dockerStreamStderr,
				`Exception in thread "main" java.lang.UnsupportedClassVersionError: p/P has been compiled by a more recent version `+
					"of the Java Runtime (class file version 69.0), this version of the Java Runtime only recognizes class file versions up to 65.0\n")}},
		// Forge 1.20.1 on Java 8: a launcher too old for argument files. It says
		// nothing about class versions, so it is not taken as a Java mismatch.
		{"Forge on Java 8", 1, [][]byte{frame(dockerStreamStderr,
			"Error: Could not find or load main class @user_jvm_args.txt\n")}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			ev := startCrashing(t, newFakeDocker(), spec(), tc.code, tc.output...)
			if ev.CrashReason != execution.CrashReasonUnspecified || ev.Detail != genericCrashDetail {
				t.Fatalf("crash = %q / %q, want the generic %q", ev.CrashReason, ev.Detail, genericCrashDetail)
			}
		})
	}
}

// The JVM's report can still be on its way when the exit is observed: the crash
// is explained once the log follow has read it.
func TestLaunchReportReadAfterTheExitStillExplainsTheCrash(t *testing.T) {
	pr, pw := io.Pipe()
	docker := newFakeDocker()
	docker.logBody = pr
	inst, err := newTestDriver(docker, nil, nil).Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	in := inst.(*instance)

	docker.exit(1, nil)
	deadline := time.Now().Add(30 * time.Second)
	for {
		in.mu.Lock()
		observed := in.exitObserved
		in.mu.Unlock()
		if observed {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("the exit was never observed")
		}
		time.Sleep(time.Millisecond)
	}
	if _, err := pw.Write(frame(dockerStreamStderr,
		"Error: LinkageError occurred while loading main class net.minecraft.bundler.Main\n"+
			"\tjava.lang.UnsupportedClassVersionError: net/minecraft/bundler/Main has been compiled by a more recent version "+
			"of the Java Runtime (class file version 65.0), this version of the Java Runtime only recognizes class file versions up to 61.0\n")); err != nil {
		t.Fatalf("write report: %v", err)
	}
	_ = pw.Close()

	ev := drainToEvent(t, inst.Events(), execution.StateCrashed)
	if ev.CrashReason != execution.CrashReasonJavaIncompatible {
		t.Fatalf("crash reason = %q, want java incompatible (detail %q)", ev.CrashReason, ev.Detail)
	}
	drainClosed(inst.Events())
}
