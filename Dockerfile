FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore \
    DATA_DIR=/data

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

# vot-cli: русская озвучка от Яндекса (github.com/FOSWLY/vot-cli)
RUN set -e; V=2.2.0; case "$(uname -m)" in \
      x86_64) A=x64 S=4ee0eed3c1fb59f19d31d18858aa1ce1b068609dc6a0ea06e39921a922a79da6;; \
      aarch64) A=arm64 S=bb1fe8595ff4ec1e0e9fa6a4c449b0eef71a2654bf1a245de8cffb94bc1d202d;; \
      *) echo "vot-cli: нет сборки для $(uname -m), перевод работать не будет"; exit 0;; \
    esac; \
    python -c "import sys, urllib.request as u; u.urlretrieve(sys.argv[1], '/tmp/vot.tgz')" \
      "https://github.com/FOSWLY/vot-cli/releases/download/$V/vot-linux-$A.tar.gz"; \
    echo "$S  /tmp/vot.tgz" | sha256sum -c; tar xzf /tmp/vot.tgz -C /tmp; \
    install -m 755 "/tmp/vot-linux-$A" /usr/local/bin/vot-cli; rm /tmp/vot.tgz "/tmp/vot-linux-$A"

COPY app/ ./
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh && mkdir -p /data

EXPOSE 8080
VOLUME ["/data"]
ENTRYPOINT ["/entrypoint.sh"]
