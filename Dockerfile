FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Install dependencies only (cached layer). Code is NOT installed into
# site-packages: it runs from /app so contracts/ and data/ sit beside it.
COPY pyproject.toml ./
RUN python -c "import tomllib; d = tomllib.load(open('pyproject.toml','rb')); print('\n'.join(d['project']['dependencies'] + d['project']['optional-dependencies']['redis']))" > /tmp/requirements.txt \
    && pip install -r /tmp/requirements.txt

COPY . /app

# Command is set per service in docker-compose.yml.
CMD ["python", "-c", "print('set a command in docker-compose.yml')"]
