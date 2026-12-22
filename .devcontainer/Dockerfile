FROM mcr.microsoft.com/devcontainers/python:1-3.12-bookworm

# Install the pinned uv executable without adding Python tooling to the user's PC.
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/
