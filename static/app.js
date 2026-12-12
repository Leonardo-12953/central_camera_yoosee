// Mostra uma alternativa clara quando o navegador não consegue exibir o vídeo
// (por exemplo, gravações H.265/HEVC no Firefox ou no Windows sem o codec).
(function () {
    "use strict";

    function markAsFailed(shell) {
        if (shell) {
            shell.classList.add("video-failed");
        }
    }

    document.querySelectorAll(".video-shell").forEach(function (shell) {
        var video = shell.querySelector("video");
        var source = shell.querySelector("source");

        if (video) {
            video.addEventListener("error", function () {
                markAsFailed(shell);
            });
            video.addEventListener("loadeddata", function () {
                shell.classList.remove("video-failed");
            });
        }

        if (source) {
            source.addEventListener("error", function () {
                markAsFailed(shell);
            });
        }
    });

    // Aviso único sobre codecs, sem impedir a reprodução normal.
    var probe = document.createElement("video");
    var supportsHevc =
        probe.canPlayType('video/mp4; codecs="hvc1"') !== "" ||
        probe.canPlayType('video/mp4; codecs="hev1"') !== "";

    if (!supportsHevc) {
        var note = document.getElementById("codec-note");
        if (note) {
            note.hidden = false;
        }
    }

    // Resumo do Live Viewer/IA na página inicial (disco já vem do servidor).
    var liveBox = document.getElementById("live-status");
    var liveText = document.getElementById("live-status-text");
    if (liveBox && liveText && liveBox.dataset.statusUrl) {
        var updateLiveStatus = function () {
            fetch(liveBox.dataset.statusUrl, { cache: "no-store" })
                .then(function (response) {
                    if (!response.ok) throw new Error("HTTP " + response.status);
                    return response.json();
                })
                .then(function (data) {
                    var cameras = data.cameras || [];
                    var running = cameras.filter(function (camera) {
                        return camera.status === "running";
                    }).length;
                    var ai = data.enabled ? "IA ativa" : "IA desativada";
                    if (data.model_error || data.face_model_error) {
                        ai = "IA com erro";
                    }
                    var faces = 0;
                    if (data.crop_faces !== false) {
                        faces = cameras.reduce(function (total, camera) {
                            return total + ((camera.faces || []).length);
                        }, 0);
                    }
                    liveText.textContent =
                        running + " de " + cameras.length + " câmera(s) ao vivo · " + ai +
                        (faces ? " · " + faces + " rosto(s) recentes" : "");
                })
                .catch(function () {
                    liveText.textContent = "Live Viewer indisponível";
                });
        };
        updateLiveStatus();
        window.setInterval(updateLiveStatus, 10000);
    }
})();
