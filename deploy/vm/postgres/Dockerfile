# Production runs 19; 18 builds only to restore a backup taken before the switch, until it is
# retired (docs/runbooks/postgres-18-retirement.md). The caller names one (`--build-arg PG_MAJOR=18|19`). PG_MAJOR and PGDATA below come from the base image.
ARG PG_MAJOR
FROM postgres:18-alpine@sha256:d3e1620b530c944afa6e887d22eb899824da68e19c52024bf98f5220c88a65b2 AS base-18
LABEL org.bfx.postgresql.base-digest="sha256:d3e1620b530c944afa6e887d22eb899824da68e19c52024bf98f5220c88a65b2"
FROM postgres:19-alpine@sha256:6b82e2d3451fb17269ec8993e3aaad8e02f8d729c8c207a0a3cb83a3e938b6b8 AS base-19
LABEL org.bfx.postgresql.base-digest="sha256:6b82e2d3451fb17269ec8993e3aaad8e02f8d729c8c207a0a3cb83a3e938b6b8"

FROM base-${PG_MAJOR} AS pgbackrest-build

ARG PG_BACKREST_VERSION=2.60.1
ARG PG_BACKREST_SHA256=c6d8190fee982f0febdd2ca5ca112f83b4b0905ef9949e9cf64a46a6cc138026

RUN apk add --no-cache \
        build-base \
        bzip2-dev \
        curl \
        curl-dev \
        lz4-dev \
        meson \
        ninja \
        openssl-dev \
        pkgconf \
        postgresql-dev \
        python3 \
        libxml2-dev \
        zlib-dev \
        zstd-dev

WORKDIR /build

RUN curl --fail --location --show-error \
        --output pgbackrest.tar.gz \
        "https://github.com/pgbackrest/pgbackrest/releases/download/release%2F${PG_BACKREST_VERSION}/pgbackrest-${PG_BACKREST_VERSION}.tar.gz" \
    && printf '%s  %s\n' "${PG_BACKREST_SHA256}" pgbackrest.tar.gz > pgbackrest.sha256 \
    && sha256sum -c pgbackrest.sha256 \
    && mkdir source \
    && tar --extract --gzip --file pgbackrest.tar.gz \
        --directory source --strip-components=1

RUN meson setup pgbackrest-build source \
        -Dlibssh2=disabled \
        -Dlibsystemd=disabled \
        -Dlibzstd=enabled
RUN ninja -C pgbackrest-build
RUN meson test -C pgbackrest-build --suite smoke --print-errorlogs
RUN install -D -m 0755 pgbackrest-build/src/pgbackrest /out/pgbackrest \
    && ldd /out/pgbackrest \
        | awk '{for (i = 1; i <= NF; i++) if ($i ~ /^\//) {name = $i; sub(/^.*\//, "", name); sub(/\(.*/, "", name); if (name !~ /^ld-musl-.*\.so\.1$/) print name}}' \
        | sort -u > /out/runtime-libraries

FROM base-${PG_MAJOR}

ARG PG_BACKREST_VERSION=2.60.1
ARG PG_BACKREST_SHA256=c6d8190fee982f0febdd2ca5ca112f83b4b0905ef9949e9cf64a46a6cc138026

LABEL org.bfx.pgbackrest.version="${PG_BACKREST_VERSION}" \
      org.bfx.pgbackrest.source-sha256="${PG_BACKREST_SHA256}"

# pgbackrest.conf serves both majors: the cluster path follows the image.
ENV PGBACKREST_PG1_PATH=${PGDATA}

COPY --from=pgbackrest-build /out/pgbackrest /usr/local/bin/pgbackrest
COPY --from=pgbackrest-build /out/runtime-libraries /tmp/pgbackrest-runtime-libraries
COPY --from=pgbackrest-build /usr/local/bin/docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
COPY deploy/vm/postgres/dr-restore-entrypoint.sh /usr/local/bin/bfx-dr-restore
COPY deploy/vm/pgbackrest/pgbackrest.conf /etc/pgbackrest/pgbackrest.conf

RUN runtime_packages="$(sed 's/^/so:/' /tmp/pgbackrest-runtime-libraries | tr '\n' ' ')" \
    && apk add --no-cache jq ${runtime_packages} \
    && chmod 0755 /usr/local/bin/pgbackrest \
        /usr/local/bin/docker-entrypoint.sh \
        /usr/local/bin/bfx-dr-restore \
    && mkdir -p /etc/pgbackrest/conf.d \
        /var/spool/pgbackrest \
        /var/log/pgbackrest \
        /dr-evidence \
    && chown -R postgres:postgres \
        /etc/pgbackrest \
        /var/spool/pgbackrest \
        /var/log/pgbackrest \
        /dr-evidence \
    && rm /tmp/pgbackrest-runtime-libraries

RUN /usr/local/bin/pgbackrest version

ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["postgres"]
