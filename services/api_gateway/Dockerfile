FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app
WORKDIR /app
COPY services/api_gateway/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
COPY services/__init__.py /app/services/__init__.py
COPY services/common /app/services/common
COPY services/api_gateway/__init__.py /app/services/api_gateway/__init__.py
COPY services/api_gateway/app /app/services/api_gateway/app
EXPOSE 8000
CMD ["uvicorn", "services.api_gateway.app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"]
