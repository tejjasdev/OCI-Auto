# Unverified in the authoring sandbox (no Docker daemon there) - build it once and run 'doctor --offline' first.
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN useradd --system --uid 10001 --create-home --home-dir /home/a1hunter a1hunter
WORKDIR /app
COPY requirements.lock pyproject.toml ./
COPY src ./src
RUN pip install -r requirements.lock && pip install --no-deps .
USER 10001
ENV A1HUNTER_CONFIG=/config/config.toml
# state (cooldown, launch intent) MUST live on a volume so restarts never shorten a cooldown
VOLUME ["/state"]
ENTRYPOINT ["a1hunter"]
CMD ["watch"]
# Run (watch-only):
#   docker run --rm --read-only --cap-drop ALL --security-opt no-new-privileges \
#     -v a1hunter-state:/state -v $PWD/config.toml:/config/config.toml:ro \
#     -v $HOME/.oci:/home/a1hunter/.oci:ro  a1hunter doctor
# (config.toml must set  state_dir = "/state"  and  config_file = "/home/a1hunter/.oci/config";
#  in ~/.oci/config the key_file path must also be the container path.)
