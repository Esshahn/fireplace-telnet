FROM python:3.13-alpine

WORKDIR /app
COPY fireplace.py .

# run as an unprivileged user
RUN adduser -D -H fireplace
USER fireplace

ENV FIREPLACE_PORT=2323 \
    FIREPLACE_MAX_CLIENTS=10 \
    PYTHONUNBUFFERED=1

EXPOSE 2323
CMD ["python", "fireplace.py", "--serve"]
