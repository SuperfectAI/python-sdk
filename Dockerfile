FROM python:3.12-alpine@sha256:c5ba3deef00c7758561a0f03c26f44f10589263d40e732b8748e0d1f38f6dd89

RUN addgroup -g 1000 app && adduser -u 1000 -G app -D app

COPY pyproject.toml requirements.lock requirements-build.lock /opt/superfect/sdk/
COPY superfect/ /opt/superfect/sdk/superfect/
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r /opt/superfect/sdk/requirements-build.lock \
    && pip install --no-cache-dir --require-hashes --no-build-isolation -r /opt/superfect/sdk/requirements.lock \
    && pip install --no-cache-dir --no-index --no-deps --no-build-isolation /opt/superfect/sdk \
    && pip uninstall -q -y hatch-requirements-txt hatchling pathspec pluggy setuptools tomlkit trove-classifiers

COPY --from=project --parents --exclude=**/__pycache__ --exclude=**/*.pyc --exclude=**/.* \
    superfect.yam[l] requirement[s].txt function[s] resource[s] email[s] migration[s] /opt/project/
RUN if [ -f /opt/project/requirements.txt ]; then pip install --no-cache-dir -r /opt/project/requirements.txt; fi
RUN python -m superfect.runner manifest --functions /opt/project/functions > /opt/superfect/manifest.json

ENV SF_FUNCTIONS_DIR=/opt/project/functions \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

USER app
EXPOSE 8080

HEALTHCHECK --interval=5s --timeout=3s --start-period=5s --retries=10 \
    CMD wget -q -O /dev/null http://127.0.0.1:8080/health || exit 1

CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--worker-class", "gthread", "--workers", "2", "--threads", "16", \
     "--timeout", "60", "--worker-tmp-dir", "/tmp", "superfect.runner:app"]
