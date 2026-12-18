# Unverified in the authoring sandbox (no Docker daemon there) - build it once and run 'doctor --offline' first.
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN useradd --system --uid 10001 --create-home --home-dir /home/a1hunter a1hunter
WORKDIR /app
COPY requirements.lock pyproject.toml ./
COPY src ./src
RUN pip install -r requirements.lock && pip install --no-deps .
ENV A1HUNTER_CONFIG=/config/config.toml
# state (cooldown, launch intent) MUST live on a volume so restarts never shorten a cooldown.
# The directory is created and owned by the non-root user BEFORE declaring the volume, otherwise a fresh
# named volume is root-owned and the tool cannot write its state.
USER root
RUN mkdir -p /state && chown 10001:10001 /state && chmod 700 /state
USER 10001
VOLUME ["/state"]
ENTRYPOINT ["a1hunter"]
CMD ["watch"]
# Run (watch-only):
#   docker run --rm --read-only --cap-drop ALL --security-opt no-new-privileges \
#     -v a1hunter-state:/state -v $PWD/config.toml:/config/config.toml:ro \
#     -v $HOME/.oci:/home/a1hunter/.oci:ro  a1hunter doctor
# (config.toml must set  state_dir = "/state"  and  config_file = "/home/a1hunter/.oci/config";
#  in ~/.oci/config the key_file path must also be the container path.)
