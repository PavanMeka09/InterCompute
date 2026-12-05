FROM pytorch/pytorch:2.7.1-cuda12.8-cudnn9-runtime
WORKDIR /opt/intercompute
ENV INTERCOMPUTE_DATASET=/opt/intercompute/mnist PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
COPY train.py .
RUN python train.py --prepare
USER 65534:65534
ENTRYPOINT ["timeout", "-k", "5s", "600s", "python", "/opt/intercompute/train.py"]
