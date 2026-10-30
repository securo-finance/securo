FROM node:22-slim AS build

WORKDIR /app

ARG VITE_APP_VERSION
ENV VITE_APP_VERSION=$VITE_APP_VERSION

COPY package.json package-lock.json .npmrc ./
RUN npm ci

COPY . .
RUN npm run build

# Serve with nginx
FROM nginxinc/nginx-unprivileged:alpine

# Dynamic Nginx DNS resolver fallback.
# This prevents Nginx from failing on boot in environments where NGINX_RESOLVER 
# is unset, while allowing PaaS to dynamically resolve upstream backends
# without hardcoding IPs or hitting 508 Loop Detected errors.
ENV PROXY_HOST=\$host

COPY --from=build /app/dist /usr/share/nginx/html
COPY default.conf.template /etc/nginx/templates/default.conf.template

# Have the image derive the DNS resolver from /etc/resolv.conf, so the same
# image proxies to the backend on Docker, Podman, Kubernetes and Railway with
# no per-platform configuration. 19-resolver.envsh turns that into
# NGINX_RESOLVER (with a Docker fallback) for the config template; setting
# NGINX_RESOLVER explicitly still overrides both.
ENV NGINX_ENTRYPOINT_LOCAL_RESOLVERS=1
# Default upload body limit for nginx's client_max_body_size. Gives headroom
# for multipart/form-data overhead above the 25 MB default for agent knowledge
# uploads and 10 MB attachments; override when raising backend upload limits
# (issue #1259).
ENV NGINX_CLIENT_MAX_BODY_SIZE=30m
COPY --chmod=755 docker-entrypoint.d/19-resolver.envsh /docker-entrypoint.d/
COPY --chmod=755 docker-entrypoint.d/19-client-max-body-size.envsh /docker-entrypoint.d/

ENV PORT=8080
ENV PROXY_SSL_VERIFY=off

EXPOSE 8080
