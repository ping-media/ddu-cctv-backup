FROM python:3.13-slim
RUN pip install --no-cache-dir "boto3>=1.36,<2" tzdata "imageio-ffmpeg>=0.6,<1"
# Log times in India time
ENV TZ=Asia/Kolkata
COPY backup.py convert.py /app/
# Fixed ID so the host can make the config file readable by this user only
USER 10001
ENTRYPOINT ["python3", "/app/backup.py"]
