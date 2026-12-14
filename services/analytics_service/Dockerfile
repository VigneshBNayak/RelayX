FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app
WORKDIR /app
COPY services/analytics_service/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
COPY services/__init__.py /app/services/__init__.py
COPY services/common /app/services/common
COPY services/analytics_service/__init__.py /app/services/analytics_service/__init__.py
COPY services/analytics_service/app /app/services/analytics_service/app
EXPOSE 8000
CMD ["uvicorn", "services.analytics_service.app.main:app", "--host", "0.0.0.0", "--port", "8000"]
