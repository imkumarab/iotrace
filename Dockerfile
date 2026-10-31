FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY iotrace ./iotrace
RUN pip install --no-cache-dir . && useradd -r -u 10001 iotrace
USER iotrace
EXPOSE 9105 8080
CMD ["iotrace-collector", "--simulate"]
