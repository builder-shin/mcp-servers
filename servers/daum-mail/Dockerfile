FROM python:3.13-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATA_DIR=/data
COPY requirements.txt .
RUN pip install --no-cache-dir --no-deps -r requirements.txt && pip check
COPY server.py remote.py .
# Railway는 볼륨을 root 소유로 마운트하므로 시작할 때 쓰기 권한을 넘긴다.
CMD install -d -m 700 -o nobody -g nogroup "$DATA_DIR" && exec setpriv --reuid=nobody --regid=nogroup --clear-groups python remote.py
