# 장애 접수 API (FastAPI). 내부 네트워크에서만 돈다. 패키지 버전은 uv.lock과 같게 고정.
FROM python:3.12.12-slim
RUN pip install --no-cache-dir fastapi==0.165.0 uvicorn==0.54.0 redis==7.4.1 pydantic==2.14.4 \
    && useradd --create-home --uid 10001 app \
    && mkdir -p /var/lib/sfa-audit && chown app:app /var/lib/sfa-audit && chmod 700 /var/lib/sfa-audit
WORKDIR /app
COPY src/secure_fin_agent/__init__.py src/secure_fin_agent/__init__.py
COPY src/secure_fin_agent/orchestrator src/secure_fin_agent/orchestrator
ENV PYTHONPATH=/app/src PYTHONDONTWRITEBYTECODE=1
USER app
EXPOSE 8000
CMD ["uvicorn", "secure_fin_agent.orchestrator.app:app", "--host", "0.0.0.0", "--port", "8000"]
