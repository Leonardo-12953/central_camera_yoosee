// Página de eventos de detecção: consome o proxy /ao-vivo do Live Viewer.
(function () {
    "use strict";

    var grid = document.getElementById("events-grid");
    var statusEl = document.getElementById("events-status");
    var countEl = document.getElementById("events-count");
    var cameraSelect = document.getElementById("events-camera");
    var refreshBtn = document.getElementById("events-refresh");
    var hintEl = document.getElementById("events-hint");

    if (!grid || !statusEl || !countEl || !cameraSelect || !refreshBtn) {
        return;
    }

    var PROXY = "/ao-vivo";
    var loading = false;

    function setStatus(message, isError) {
        statusEl.textContent = message;
        statusEl.classList.toggle("text-danger", !!isError);
        statusEl.hidden = !message;
    }

    function formatDate(value) {
        var date = new Date(value);
        if (isNaN(date.getTime())) {
            return value || "";
        }
        return date.toLocaleString("pt-BR");
    }

    // O snapshot deve continuar no mesmo servidor (evita link externo
    // injetado por um evento adulterado).
    function safeSnapshotUrl(value) {
        if (typeof value !== "string" || !value) {
            return "";
        }
        if (value.charAt(0) === "/") {
            return value;
        }
        try {
            var parsed = new URL(value, window.location.origin);
            if (parsed.origin === window.location.origin) {
                return parsed.pathname + parsed.search;
            }
        } catch (_) {
            return "";
        }
        return "";
    }

    function buildCard(event) {
        var card = document.createElement("article");
        card.className = "event-card";

        var snapshotUrl = safeSnapshotUrl(event.snapshot_url);
        var thumb = document.createElement(snapshotUrl ? "a" : "div");
        thumb.className = "event-thumb";
        if (snapshotUrl) {
            thumb.href = snapshotUrl;
            thumb.target = "_blank";
            thumb.rel = "noopener";
            var img = document.createElement("img");
            img.src = snapshotUrl;
            img.alt = "Snapshot do evento na câmera " +
                (event.camera_name || event.camera_id || "");
            img.loading = "lazy";
            img.addEventListener("error", function () {
                img.remove();
                thumb.classList.add("thumb-missing");
            });
            thumb.appendChild(img);
        } else {
            thumb.classList.add("thumb-missing");
        }
        card.appendChild(thumb);

        var body = document.createElement("div");
        body.className = "event-body";

        var title = document.createElement("strong");
        title.textContent = event.camera_name || event.camera_id || "Câmera";
        body.appendChild(title);

        var when = document.createElement("span");
        when.className = "event-when";
        when.textContent = formatDate(event.timestamp);
        body.appendChild(when);

        var people = Number(event.people || 1);
        var meta = document.createElement("span");
        meta.className = "event-meta";
        meta.textContent = "Pessoa detectada" +
            (people > 1 ? " · " + people + " na cena" : "");
        body.appendChild(meta);

        card.appendChild(body);
        return card;
    }

    function render(events) {
        grid.textContent = "";
        if (!events.length) {
            grid.hidden = true;
            hintEl.hidden = true;
            countEl.textContent = "";
            setStatus(
                cameraSelect.value
                    ? "Nenhum evento para esta câmera ainda."
                    : "Nenhum evento de detecção registrado ainda.",
                false
            );
            return;
        }
        var fragment = document.createDocumentFragment();
        events.forEach(function (event) {
            fragment.appendChild(buildCard(event));
        });
        grid.appendChild(fragment);
        grid.hidden = false;
        hintEl.hidden = false;
        countEl.textContent = events.length + " evento(s)";
        setStatus("", false);
    }

    function fillCameras(cameras) {
        var selected = cameraSelect.value;
        while (cameraSelect.options.length > 1) {
            cameraSelect.remove(1);
        }
        cameras.forEach(function (camera) {
            if (!camera || !camera.id) {
                return;
            }
            var option = document.createElement("option");
            option.value = camera.id;
            option.textContent = camera.name || camera.id;
            cameraSelect.appendChild(option);
        });
        if (selected) {
            cameraSelect.value = selected;
            if (cameraSelect.value !== selected) {
                cameraSelect.value = "";
            }
        }
    }

    function loadCameras() {
        return fetch(PROXY + "/api/status", { cache: "no-store" })
            .then(function (response) {
                if (!response.ok) {
                    throw new Error("HTTP " + response.status);
                }
                return response.json();
            })
            .then(function (data) {
                fillCameras((data && data.cameras) || []);
            })
            .catch(function () {
                // Sem a lista, o filtro continua em "Todas as câmeras".
            });
    }

    function loadEvents() {
        if (loading) {
            return Promise.resolve();
        }
        loading = true;
        refreshBtn.disabled = true;
        var params = new URLSearchParams();
        params.set("limit", "100");
        if (cameraSelect.value) {
            params.set("camera", cameraSelect.value);
        }
        setStatus("Carregando eventos…", false);
        return fetch(PROXY + "/api/events?" + params.toString(), { cache: "no-store" })
            .then(function (response) {
                if (!response.ok) {
                    throw new Error("HTTP " + response.status);
                }
                return response.json();
            })
            .then(function (data) {
                render((data && data.events) || []);
            })
            .catch(function (error) {
                grid.hidden = true;
                hintEl.hidden = true;
                countEl.textContent = "";
                setStatus(
                    "Não foi possível carregar os eventos (" + error.message +
                    "). Verifique se o Live Viewer está em execução.",
                    true
                );
            })
            .finally(function () {
                loading = false;
                refreshBtn.disabled = false;
            });
    }

    refreshBtn.addEventListener("click", function () {
        loadCameras().then(loadEvents);
    });
    cameraSelect.addEventListener("change", loadEvents);

    loadCameras().then(loadEvents);
    window.setInterval(function () {
        if (!document.hidden) {
            loadEvents();
        }
    }, 20000);
})();
