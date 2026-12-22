# Stub "MC server" image for the container-driver e2e scenarios.
# The container driver runs `java <args>` as the container command
# (containerdriver.containerCmd); this image provides a `java` shim on PATH that
# branches on its argv (see worker/test/e2e/stub/java):
#
#   - A Forge SUPERVISED INSTALL invocation (`java -jar server.jar --installServer`)
#     CREATES the launch artifact the driver's post-install re-plan globs for —
#     libraries/net/minecraftforge/forge/<v>/unix_args.txt — under the bind-mounted
#     working dir and exits 0, standing in for a real forge installer without a JRE
#     or any download.
#   - Any OTHER invocation (a plain JAR launch, or a Forge args-file launch) blocks
#     until SIGTERM, so the container stays in the running state a real Minecraft
#     server would — a long-lived container the restart/stop paths can stop and
#     recreate. SIGTERM ends it promptly.
#
# It needs no JRE, no JAR, and no network listener.
FROM alpine@sha256:4bcff63911fcb4448bd4fdacec207030997caf25e9bea4045fa6c8c44de311d1

COPY java /usr/local/bin/java
RUN chmod +x /usr/local/bin/java

ENTRYPOINT []
