ARG ORCA_BASE
FROM ${ORCA_BASE} AS orca
FROM public.ecr.aws/docker/library/buildpack-deps@sha256:23479f0336f9f8dca3bc45bb0d5ad61c47993892cc31248455e08f43117fb682
COPY --from=orca /opt/orca /opt/orca
COPY --from=orca /usr/local/ /usr/local/
RUN ldconfig && git --version && /usr/local/bin/python --version
USER 65534:65534
