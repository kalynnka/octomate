ARG OCTOMATE_IMAGE
FROM scratch AS reh-arm64
ADD --checksum=sha256:d90ce444e4fdc995b087b163e6400a59bf0f522c98cb80ea60963db83ab0d355 https://github.com/VSCodium/vscodium/releases/download/1.143.17232/vscodium-reh-linux-arm64-1.143.17232.tar.gz /reh.tar.gz
FROM scratch AS reh-amd64
ADD --checksum=sha256:7ac6cec1343f2734be8ccf34bc8dbf5176e315295cec78ad34712f254d7f40ef https://github.com/VSCodium/vscodium/releases/download/1.143.17232/vscodium-reh-linux-x64-1.143.17232.tar.gz /reh.tar.gz
FROM reh-${TARGETARCH} AS reh

FROM ${OCTOMATE_IMAGE}
ARG OCTOMATE_IMAGE
ENV OCTOMATE_HABITAT_IMAGE=${OCTOMATE_IMAGE}
USER root
COPY --from=reh /reh.tar.gz /tmp/reh.tar.gz
RUN mkdir -p /opt/octomate/reh \
    && tar -xzf /tmp/reh.tar.gz -C /opt/octomate/reh \
    && rm /tmp/reh.tar.gz
ADD --checksum=sha256:2fa3f8948a0a17ea30b62845caf1ee8aae8b55b5417273920ca2df2642209e0e https://raw.githubusercontent.com/VSCodium/vscodium/1.143.17232/LICENSE /opt/octomate/reh/LICENSE
COPY files/home/setup-codex.sh /usr/local/lib/octomate/setup-codex.sh
RUN mkdir -p /volumes && chown agent /volumes
USER agent
ENTRYPOINT ["/bin/bash"]
CMD []
