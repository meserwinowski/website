FROM scratch
COPY runtime/ /
COPY dist/ /site/dist/
COPY server.mjs /site/server.mjs
USER 65532:65532
ENTRYPOINT ["/node", "/site/server.mjs"]
