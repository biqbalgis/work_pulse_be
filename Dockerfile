# ===========================
# BUILDER STAGE
# ===========================
FROM python:3.12-slim AS builder

# Set environment variables
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Install build dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libpq-dev \
    gcc \
    && rm -rf /var/lib/apt/lists/*

# Install python dependencies
COPY requirements.txt .
RUN pip wheel --no-cache-dir --no-deps --wheel-dir /app/wheels -r requirements.txt

# ===========================
# FINAL STAGE
# ===========================
FROM python:3.12-slim

# Create a non-root user
RUN groupadd -r appuser && useradd -r -g appuser appuser

# Set environment variables
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/home/appuser

WORKDIR /app

# Install runtime dependencies (libpq for postgres)
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq5 \
    netcat-openbsd \
    && rm -rf /var/lib/apt/lists/*

# Copy wheels from builder
COPY --from=builder /app/wheels /wheels
COPY --from=builder /app/requirements.txt .

# Install dependencies
RUN pip install --no-cache /wheels/*

# Copy project files first
COPY . /app/

# Copy and set up entrypoint script (do this AFTER copying project files to ensure it's fresh)
COPY entrypoint.sh /app/entrypoint.sh
RUN sed -i 's/\r$//g' /app/entrypoint.sh && chmod +x /app/entrypoint.sh

# Create directory for static and media files and give ownership to appuser
RUN mkdir -p /app/staticfiles /app/media && chown -R appuser:appuser /app

# Switch to non-root user
USER appuser

# Collect static files. .env is not in the image (.dockerignore): the real settings come from the container's
# environment at run time, so the build passes throwaway values for the settings that have no default.
RUN SECRET_KEY=dummy-build-key DEBUG=False \
    DB_NAME=build DB_USER=build DB_PASSWORD=build DB_HOST=localhost DB_PORT=5432 \
    MSGRAPH_CLIENT_ID=build MSGRAPH_TENANT_ID=build MSGRAPH_CLIENT_SECRET=build MSGRAPH_USER_ID=build \
    DEFAULT_FROM_EMAIL=build@example.com \
    python manage.py collectstatic --noinput

# Expose port
EXPOSE 8000

# Set entrypoint
ENTRYPOINT ["/app/entrypoint.sh"]

# Default command
CMD ["gunicorn", "work_pulse_be.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "3"]
