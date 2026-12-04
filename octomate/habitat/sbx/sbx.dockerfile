ARG OCTOMATE_IMAGE
FROM ${OCTOMATE_IMAGE}
ARG OCTOMATE_IMAGE
ENV OCTOMATE_HABITAT_IMAGE=${OCTOMATE_IMAGE}
COPY files/home/setup-codex.sh /usr/local/lib/octomate/setup-codex.sh
ENTRYPOINT ["/bin/bash"]
CMD []
