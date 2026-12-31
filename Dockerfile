FROM mcr.microsoft.com/playwright:v1.56.0-noble
WORKDIR /w
RUN npm init -y >/dev/null && npm i playwright@1.56.0
COPY *.wav voz.js /w/
CMD ["node","voz.js"]
