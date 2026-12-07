FROM registry.access.redhat.com/ubi9/python-312:latest
WORKDIR /opt/app-root/src
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY dashboard.py ./
COPY templates/ templates/
COPY static/ static/
CMD ["gunicorn", "--bind", "127.0.0.1:8080", "--workers", "1", "--threads", "4", "dashboard:create_app()"]
