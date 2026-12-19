FROM docker.io/cm2network/steamcmd:latest

LABEL org.opencontainers.image.source="https://github.com/herheliuk/rust-dedicated"
LABEL org.opencontainers.image.authors="Andrii Herheliuk <andrii@herheliuk.com>"
LABEL org.opencontainers.image.licenses="MIT"

RUN mkdir -p /home/steam/rustserver/server/my_server_identity/cfg \
             /home/steam/rustserver/HarmonyMods \
             /home/steam/rustserver/HarmonyMods_Data \
             /home/steam/new_version

WORKDIR /home/steam/rustserver

COPY --chown=steam:steam . .

RUN chmod +x entrypoint.sh

ENTRYPOINT ["./entrypoint.sh"]
