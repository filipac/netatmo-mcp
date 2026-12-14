FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 DATA_DIR=/data FASTMCP_HOME=/data/fastmcp
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY netatmo.py jobs.py server.py ./
RUN useradd --system --uid 10001 app && mkdir /data && chown app /data
USER app
VOLUME /data
EXPOSE 8000
CMD ["python", "server.py"]
