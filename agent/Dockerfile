# syntax=docker/dockerfile:1.7
# =============================================================================
# The agent firmware builder. **Off-box only.**
# =============================================================================
# One pinned ESP-IDF builder, N per-target bundles. The upstream image already
# carries every target's toolchain, so building a separate builder per chip would
# duplicate ~5 GB for nothing (DECISIONS.md, R0-infra-2).
#
# THE PIN IS A DIGEST, and the tag next to it is documentation. Changing the IDF
# version changes firmware behaviour on every board flashed afterwards, so bumping it
# is a DECISIONS.md entry, not a chore — docs/runbooks/agent-build.md.
#
# Two outputs from one definition, which is why this is a `docker build` and not a
# bind-mounted `docker run`: `--output type=local,dest=agent/dist/<target>` writes the
# host bundle as the invoking user, and `-t …/fleetforge-agent-<target>` produces the
# tiny `FROM scratch` image pushed to Artifact Registry. A bind mount would write
# root-owned files into the repo (`-u $(id -u)` breaks IDF's export scripts, which need
# $HOME) and would let a stale host `sdkconfig` override sdkconfig.defaults.
#
#     just agent-build esp32       # bundle into agent/dist/esp32/
#     just agent-push  esp32       # same build, pushed as an OCI image
# =============================================================================

ARG IDF_IMAGE=espressif/idf:v5.5.5@sha256:a9231d0697ab8f7517cc072e93b7c83e04907bfbfba80b6440d7dbbf90665cf2

FROM ${IDF_IMAGE} AS builder

# The IDF toolchain is only on PATH after `. $IDF_PATH/export.sh` — that is what the
# upstream ENTRYPOINT does, and a bare `RUN idf.py build` fails with "idf.py: not found".
# `export.sh` is bash, so the default /bin/sh will not do either.
SHELL ["/bin/bash", "-c"]

ARG IDF_TARGET=esp32
ARG SOURCE_COMMIT=unknown
ARG IDF_IMAGE
# OFF unless explicitly asked for. `=1` builds a deliberately broken agent for the live
# confirm/rollback test — see the FF_ROLLBACK_TEST block in CMakeLists.txt. Such a build
# renames itself to <version>-rbtest and must only ever be uploaded as a deployable
# ARTIFACT, never published to the flasher catalog with `just agent-publish`.
ARG FF_ROLLBACK_TEST=0
# EMPTY unless explicitly asked for. `bootloop` or `hang` builds a deliberately broken
# agent for the failure-mode tests (R2-test-1) — see the FF_FAULT_TEST block in
# CMakeLists.txt. It renames itself to <version>-bltest / -hangtest and, like -rbtest, is
# an ARTIFACT only: `just agent-publish` refuses it.
ARG FF_FAULT_TEST=
# OFF unless explicitly asked for. `=1` appends agent/sdkconfig.debug (heap poisoning +
# stack canaries, M2 F-4) for debug and QEMU R9 simulation runs only.
ARG FF_DEBUG_CHECKS=0
ARG FF_SECURE_BOOT_V2=0
ARG FF_OTA_PRODUCTION_BUILD=0
ARG FF_OTA_SIGNING_PUBKEY_PRIMARY_PEM=""
ARG FF_OTA_SIGNING_PUBKEY_SECONDARY_PEM=""

WORKDIR /project
COPY . /project

# No `sdkconfig` exists in here (agent/.dockerignore excludes it), so SDKCONFIG_DEFAULTS
# is authoritative on every build — see the header of agent/sdkconfig.defaults.
RUN . $IDF_PATH/export.sh \
 && KEY_CMAKE_ARGS=() \
 && if [[ -n "${FF_OTA_SIGNING_PUBKEY_PRIMARY_PEM}" || -n "${FF_OTA_SIGNING_PUBKEY_SECONDARY_PEM}" ]]; then \
      mkdir -p /tmp/ff_ota_keys \
      && printf '%s\n' "${FF_OTA_SIGNING_PUBKEY_PRIMARY_PEM}" > /tmp/ff_ota_keys/primary.pem \
      && printf '%s\n' "${FF_OTA_SIGNING_PUBKEY_SECONDARY_PEM}" > /tmp/ff_ota_keys/secondary.pem \
      && KEY_CMAKE_ARGS+=(-DFF_OTA_SIGNING_PUBKEY_PRIMARY_FILE=/tmp/ff_ota_keys/primary.pem -DFF_OTA_SIGNING_PUBKEY_SECONDARY_FILE=/tmp/ff_ota_keys/secondary.pem); \
    fi \
 && SDKCONFIG_FILES="sdkconfig.defaults;sdkconfig.defaults.${IDF_TARGET}" \
 && PARTITIONS_FILE="partitions.csv" \
 && MANIFEST_SB_FLAGS=() \
 && if [[ "${FF_DEBUG_CHECKS}" == "1" ]]; then \
      SDKCONFIG_FILES="${SDKCONFIG_FILES};sdkconfig.debug"; \
    fi \
 && if [[ "${FF_SECURE_BOOT_V2}" == "1" ]]; then \
      SDKCONFIG_FILES="${SDKCONFIG_FILES};sdkconfig.secureboot"; \
      if [[ -f "sdkconfig.secureboot.${IDF_TARGET}" ]]; then \
        SDKCONFIG_FILES="${SDKCONFIG_FILES};sdkconfig.secureboot.${IDF_TARGET}"; \
      fi; \
      PARTITIONS_FILE="partitions.secureboot.csv"; \
      MANIFEST_SB_FLAGS+=(--secure-boot-v2 --partition-layout ab-4m-sb2-v1); \
    fi \
 && idf.py -B build -DIDF_TARGET=${IDF_TARGET} \
      -DSDKCONFIG_DEFAULTS="${SDKCONFIG_FILES}" \
      -DFF_ROLLBACK_TEST=${FF_ROLLBACK_TEST} \
      -DFF_FAULT_TEST=${FF_FAULT_TEST} \
      -DFF_DEBUG_CHECKS=${FF_DEBUG_CHECKS} \
      -DFF_OTA_PRODUCTION_BUILD=${FF_OTA_PRODUCTION_BUILD} \
      "${KEY_CMAKE_ARGS[@]}" \
      build \
 && python3 tools/make_manifest.py \
      --build-dir build --out /out --partitions "${PARTITIONS_FILE}" \
      --source-commit "${SOURCE_COMMIT}" --idf-image "${IDF_IMAGE}" \
      "${MANIFEST_SB_FLAGS[@]}"

# The published artefact is the bundle and nothing else: no toolchain, no layers, no
# base image to keep patched. ~1.2 MB in the registry, and a digest to quote.
FROM scratch AS export
COPY --from=builder /out/ /
