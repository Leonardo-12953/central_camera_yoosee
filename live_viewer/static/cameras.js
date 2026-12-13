(() => {
  "use strict";

  const BASE_PATH = (document.documentElement.dataset.basePath || "").replace(/\/$/, "");
  const apiUrl = (path) => `${BASE_PATH}${path.startsWith("/") ? path : "/" + path}`;
  const csrfToken = () => (window.__LYSEC_CSRF__ || document.querySelector('meta[name="csrf-token"]')?.content || "").trim();
  const withCsrf = (headers = {}) => {
    const token = csrfToken();
    return token ? { ...headers, "X-CSRF-Token": token } : { ...headers };
  };

  const dialog = document.getElementById("add-camera-dialog");
  const form = document.getElementById("add-camera-form");
  const openButton = document.getElementById("add-camera-btn");
  const errorBox = document.getElementById("add-camera-error");
  const submitButton = document.getElementById("add-camera-submit");
  const sourceType = document.getElementById("cam-source-type");
  const sourceUrlField = document.querySelector("[data-source-url-field]");
  const rtspFields = Array.from(document.querySelectorAll("[data-rtsp-only]"));
  let rtspSnapshot = null;

  if (!dialog || !form || !openButton) return;

  function setAddValue(id, value) {
    const field = document.getElementById(id);
    if (field) field.value = value;
  }

  function getAddValue(id, fallback) {
    const field = document.getElementById(id);
    return field ? field.value : fallback;
  }

  function applySourceType() {
    const isPublic = Boolean(sourceType && sourceType.value === "public");
    if (sourceUrlField) sourceUrlField.hidden = !isPublic;
    rtspFields.forEach((field) => { field.hidden = isPublic; });

    if (isPublic && rtspSnapshot === null) {
      rtspSnapshot = {
        host: getAddValue("cam-host", ""),
        port: getAddValue("cam-port", "554"),
        username: getAddValue("cam-user", "admin"),
        password: getAddValue("cam-password", ""),
        path: getAddValue("cam-path", "/onvif1"),
        transport: getAddValue("cam-transport", "udp"),
      };
      // A fonte pública não usa RTSP; o viewer só precisa do link. Estes
      // valores existem para manter o cadastro compatível com o config.json.
      setAddValue("cam-host", "youtube.com");
      setAddValue("cam-port", "443");
      setAddValue("cam-user", "publico");
      setAddValue("cam-password", "publico");
      setAddValue("cam-path", "/");
      setAddValue("cam-transport", "tcp");
    } else if (!isPublic && rtspSnapshot !== null) {
      setAddValue("cam-host", rtspSnapshot.host);
      setAddValue("cam-port", rtspSnapshot.port);
      setAddValue("cam-user", rtspSnapshot.username);
      setAddValue("cam-password", rtspSnapshot.password);
      setAddValue("cam-path", rtspSnapshot.path);
      setAddValue("cam-transport", rtspSnapshot.transport);
      rtspSnapshot = null;
    }
  }

  if (sourceType) sourceType.addEventListener("change", applySourceType);
  applySourceType();

  function closeDialog() {
    if (typeof dialog.close === "function" && dialog.open) dialog.close();
    else dialog.removeAttribute("open");
  }

  function showError(message) {
    if (!errorBox) return;
    errorBox.textContent = message;
    errorBox.hidden = false;
  }

  function clearError() {
    if (!errorBox) return;
    errorBox.textContent = "";
    errorBox.hidden = true;
  }

  openButton.addEventListener("click", () => {
    clearError();
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.setAttribute("open", "");
    const nameField = document.getElementById("cam-name");
    if (nameField) nameField.focus();
  });

  dialog.querySelectorAll("[data-close]").forEach((button) => {
    button.addEventListener("click", closeDialog);
  });

  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) closeDialog();
  });
  dialog.addEventListener("cancel", clearError);

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    clearError();

    const data = new FormData(form);
    const sourceTypeValue = String(data.get("source_type") || "rtsp");
    const sourceUrl = String(data.get("source_url") || "").trim();
    if (sourceTypeValue === "public" && !sourceUrl) {
      showError("Informe o link da transmissão pública.");
      return;
    }
    const payload = {
      source_type: sourceTypeValue,
      source_url: sourceUrl,
      name: String(data.get("name") || ""),
      host: String(data.get("host") || ""),
      port: Number(data.get("port")),
      username: String(data.get("username") || ""),
      password: String(data.get("password") || ""),
      path: String(data.get("path") || ""),
      transport: String(data.get("transport") || "udp"),
      output_width: Number(data.get("output_width")),
      output_height: Number(data.get("output_height")),
      input_fps: Number(data.get("input_fps")),
      video_bitrate: String(data.get("video_bitrate") || ""),
      audio_bitrate: String(data.get("audio_bitrate") || ""),
    };

    submitButton.disabled = true;
    submitButton.textContent = "Adicionando…";
    try {
      const response = await fetch(apiUrl("/api/cameras"), {
        method: "POST",
        headers: withCsrf({ "Content-Type": "application/json" }),
        body: JSON.stringify(payload),
      });
      const result = await response.json().catch(() => ({}));
      if (!response.ok || !result.ok) {
        showError(result.error || `Não foi possível adicionar a câmera (HTTP ${response.status}).`);
        return;
      }
      closeDialog();
      window.location.reload();
    } catch (_) {
      showError("Não foi possível contatar o servidor do visualizador.");
    } finally {
      submitButton.disabled = false;
      submitButton.textContent = "Adicionar câmera";
    }
  });

  const renameDialog = document.getElementById("rename-camera-dialog");
  const renameForm = document.getElementById("rename-camera-form");
  const renameInput = document.getElementById("rename-name");
  const renameHint = document.getElementById("rename-camera-hint");
  const renameError = document.getElementById("rename-camera-error");
  const renameSubmit = document.getElementById("rename-camera-submit");
  let editingId = null;

  if (renameDialog && renameForm && renameInput) {
    function closeRename() {
      if (typeof renameDialog.close === "function" && renameDialog.open) renameDialog.close();
      else renameDialog.removeAttribute("open");
    }

    function showRenameError(message) {
      if (!renameError) return;
      renameError.textContent = message;
      renameError.hidden = false;
    }

    function clearRenameError() {
      if (!renameError) return;
      renameError.textContent = "";
      renameError.hidden = true;
    }

    document.addEventListener("click", (event) => {
      const button = event.target && event.target.closest
        ? event.target.closest('[data-role="rename"]')
        : null;
      if (!button) return;
      const card = button.closest("[data-camera]");
      if (!card) return;
      editingId = card.dataset.camera;
      const title = card.querySelector("h2");
      const currentName = title ? title.textContent.trim() : editingId;
      renameInput.value = currentName;
      if (renameHint) renameHint.textContent = `Câmera atual: ${currentName}`;
      clearRenameError();
      if (typeof renameDialog.showModal === "function") renameDialog.showModal();
      else renameDialog.setAttribute("open", "");
      renameInput.focus();
      renameInput.select();
    });

    renameDialog.querySelectorAll("[data-rename-close]").forEach((button) => {
      button.addEventListener("click", closeRename);
    });
    renameDialog.addEventListener("click", (event) => {
      if (event.target === renameDialog) closeRename();
    });
    renameDialog.addEventListener("cancel", clearRenameError);

    renameForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      clearRenameError();
      const name = renameInput.value.trim();
      if (!name || !editingId) {
        showRenameError("Informe o nome da câmera.");
        return;
      }

      renameSubmit.disabled = true;
      renameSubmit.textContent = "Salvando…";
      try {
        const response = await fetch(
          apiUrl(`/api/cameras/${encodeURIComponent(editingId)}/rename`),
          {
            method: "POST",
            headers: withCsrf({ "Content-Type": "application/json" }),
            body: JSON.stringify({ name }),
          }
        );
        const result = await response.json().catch(() => ({}));
        if (!response.ok || !result.ok) {
          showRenameError(result.error || `Não foi possível salvar o nome (HTTP ${response.status}).`);
          return;
        }
        closeRename();
        window.location.reload();
      } catch (_) {
        showRenameError("Não foi possível contatar o servidor do visualizador.");
      } finally {
        renameSubmit.disabled = false;
        renameSubmit.textContent = "Salvar nome";
      }
    });
  }

  const removeDialog = document.getElementById("remove-camera-dialog");
  const removeForm = document.getElementById("remove-camera-form");
  const removeHint = document.getElementById("remove-camera-hint");
  const removeError = document.getElementById("remove-camera-error");
  const removeSubmit = document.getElementById("remove-camera-submit");
  let removingId = null;

  if (removeDialog && removeForm && removeSubmit) {
    function closeRemove() {
      if (typeof removeDialog.close === "function" && removeDialog.open) removeDialog.close();
      else removeDialog.removeAttribute("open");
    }

    function showRemoveError(message) {
      if (!removeError) return;
      removeError.textContent = message;
      removeError.hidden = false;
    }

    function clearRemoveError() {
      if (!removeError) return;
      removeError.textContent = "";
      removeError.hidden = true;
    }

    document.addEventListener("click", (event) => {
      const button = event.target && event.target.closest
        ? event.target.closest('[data-role="remove"]')
        : null;
      if (!button) return;
      const card = button.closest("[data-camera]");
      if (!card) return;
      removingId = card.dataset.camera;
      const title = card.querySelector("h2");
      const name = title ? title.textContent.trim() : removingId;
      if (removeHint) {
        removeHint.textContent = `Remover "${name}"? O stream desta câmera será encerrado.`;
      }
      clearRemoveError();
      if (typeof removeDialog.showModal === "function") removeDialog.showModal();
      else removeDialog.setAttribute("open", "");
      removeSubmit.focus();
    });

    removeDialog.querySelectorAll("[data-remove-close]").forEach((button) => {
      button.addEventListener("click", closeRemove);
    });
    removeDialog.addEventListener("click", (event) => {
      if (event.target === removeDialog) closeRemove();
    });
    removeDialog.addEventListener("cancel", clearRemoveError);

    removeForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      clearRemoveError();
      if (!removingId) {
        showRemoveError("Selecione uma câmera para remover.");
        return;
      }

      removeSubmit.disabled = true;
      removeSubmit.textContent = "Removendo…";
      try {
        const response = await fetch(
          apiUrl(`/api/cameras/${encodeURIComponent(removingId)}/remove`),
          { method: "POST", headers: withCsrf() }
        );
        const result = await response.json().catch(() => ({}));
        if (!response.ok || !result.ok) {
          showRemoveError(result.error || `Não foi possível remover a câmera (HTTP ${response.status}).`);
          return;
        }
        closeRemove();
        window.location.reload();
      } catch (_) {
        showRemoveError("Não foi possível contatar o servidor do visualizador.");
      } finally {
        removeSubmit.disabled = false;
        removeSubmit.textContent = "Remover câmera";
      }
    });
  }

  const settingsDialog = document.getElementById("settings-camera-dialog");
  const settingsForm = document.getElementById("settings-camera-form");
  const settingsHint = document.getElementById("settings-camera-hint");
  const settingsError = document.getElementById("settings-camera-error");
  const settingsSubmit = document.getElementById("settings-camera-submit");
  const passwordField = document.getElementById("settings-password");
  const showPassword = document.getElementById("settings-show-password");
  let settingsId = null;

  if (settingsDialog && settingsForm && settingsSubmit) {
    function closeSettings() {
      if (typeof settingsDialog.close === "function" && settingsDialog.open) settingsDialog.close();
      else settingsDialog.removeAttribute("open");
    }

    function showSettingsError(message) {
      if (!settingsError) return;
      settingsError.textContent = message;
      settingsError.hidden = false;
    }

    function clearSettingsError() {
      if (!settingsError) return;
      settingsError.textContent = "";
      settingsError.hidden = true;
    }

    function setSetting(name, value) {
      const field = settingsForm.elements[name];
      if (field) field.value = value == null ? "" : String(value);
    }

    function fillSettings(camera) {
      setSetting("id", camera.id || settingsId);
      setSetting("name", camera.name || "");
      setSetting("host", camera.host || "");
      setSetting("port", camera.port || 554);
      setSetting("username", camera.username || "");
      setSetting("secret", camera.secret || "");
      setSetting("password", camera.password || "");
      if (passwordField) {
        passwordField.placeholder = camera.has_password
          ? "Senha salva — deixe em branco para manter"
          : "Digite a senha da câmera";
      }
      setSetting("path", camera.path || "");
      setSetting("transport", camera.transport || "udp");
      setSetting("enabled", camera.enabled === false ? "false" : "true");
      setSetting("detection_enabled",
        camera.detection_enabled === true ? "true"
          : camera.detection_enabled === false ? "false" : "inherit");
      setSetting("source_url", camera.source_url || "");
      setSetting("output_width", camera.output_width || 1280);
      setSetting("output_height", camera.output_height == null ? 0 : camera.output_height);
      setSetting("input_fps", camera.input_fps || 15);
      setSetting("video_bitrate", camera.video_bitrate || "2500k");
      setSetting("audio_bitrate", camera.audio_bitrate || "64k");
      if (settingsHint) {
        settingsHint.textContent = `Câmera ${camera.name || settingsId} (${settingsId}). ` +
          "Salvar aplica as mudanças e reinicia o stream.";
      }
    }

    if (showPassword) {
      showPassword.addEventListener("change", () => {
        if (passwordField) passwordField.type = showPassword.checked ? "text" : "password";
      });
    }

    document.addEventListener("click", async (event) => {
      const button = event.target && event.target.closest
        ? event.target.closest('[data-role="settings"]')
        : null;
      if (!button) return;
      const card = button.closest("[data-camera]");
      if (!card) return;

      settingsId = card.dataset.camera;
      clearSettingsError();
      if (showPassword) showPassword.checked = false;
      if (passwordField) passwordField.type = "password";
      settingsSubmit.disabled = true;
      if (typeof settingsDialog.showModal === "function") settingsDialog.showModal();
      else settingsDialog.setAttribute("open", "");

      try {
        const response = await fetch(
          apiUrl(`/api/cameras/${encodeURIComponent(settingsId)}`),
          { headers: { "Cache-Control": "no-store" } }
        );
        const result = await response.json().catch(() => ({}));
        if (!response.ok || !result.ok) {
          throw new Error(result.error || `Não foi possível carregar (HTTP ${response.status}).`);
        }
        fillSettings(result.camera || {});
        const nameField = settingsForm.elements["name"];
        if (nameField) nameField.focus();
      } catch (error) {
        showSettingsError(error && error.message
          ? error.message
          : "Não foi possível contatar o servidor do visualizador.");
      } finally {
        settingsSubmit.disabled = false;
      }
    });

    settingsDialog.querySelectorAll("[data-settings-close]").forEach((button) => {
      button.addEventListener("click", closeSettings);
    });
    settingsDialog.addEventListener("click", (event) => {
      if (event.target === settingsDialog) closeSettings();
    });
    settingsDialog.addEventListener("cancel", clearSettingsError);

    settingsForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      clearSettingsError();
      if (!settingsId) {
        showSettingsError("Selecione uma câmera para configurar.");
        return;
      }

      const data = new FormData(settingsForm);
      const detection = String(data.get("detection_enabled") || "inherit");
      const payload = {
        name: String(data.get("name") || ""),
        host: String(data.get("host") || ""),
        port: Number(data.get("port")),
        username: String(data.get("username") || ""),
        password: String(data.get("password") || ""),
        path: String(data.get("path") || ""),
        transport: String(data.get("transport") || "udp"),
        enabled: String(data.get("enabled") || "true") === "true",
        detection_enabled: detection === "inherit" ? null : detection === "true",
        source_url: String(data.get("source_url") || ""),
        output_width: Number(data.get("output_width")),
        output_height: Number(data.get("output_height")),
        input_fps: Number(data.get("input_fps")),
        video_bitrate: String(data.get("video_bitrate") || ""),
        audio_bitrate: String(data.get("audio_bitrate") || ""),
      };

      settingsSubmit.disabled = true;
      settingsSubmit.textContent = "Salvando…";
      try {
        const response = await fetch(
          apiUrl(`/api/cameras/${encodeURIComponent(settingsId)}/update`),
          {
            method: "POST",
            headers: withCsrf({ "Content-Type": "application/json" }),
            body: JSON.stringify(payload),
          }
        );
        const result = await response.json().catch(() => ({}));
        if (!response.ok || !result.ok) {
          showSettingsError(result.error || `Não foi possível salvar (HTTP ${response.status}).`);
          return;
        }
        closeSettings();
        window.location.reload();
      } catch (_) {
        showSettingsError("Não foi possível contatar o servidor do visualizador.");
      } finally {
        settingsSubmit.disabled = false;
        settingsSubmit.textContent = "Salvar configurações";
      }
    });
  }

  // ----------------------------------------------------------------- ajustes da IA
  const aiBtn = document.getElementById("ai-settings-btn");
  const aiDialog = document.getElementById("ai-settings-dialog");
  const aiForm = document.getElementById("ai-settings-form");
  const aiError = document.getElementById("ai-settings-error");
  const aiSubmit = document.getElementById("ai-settings-submit");

  if (aiBtn && aiDialog && aiForm && aiSubmit) {
    function showAiError(message) {
      if (!aiError) return;
      aiError.textContent = message;
      aiError.hidden = false;
    }
    function clearAiError() {
      if (!aiError) return;
      aiError.textContent = "";
      aiError.hidden = true;
    }
    function closeAi() {
      clearAiError();
      if (typeof aiDialog.close === "function" && aiDialog.open) aiDialog.close();
      else aiDialog.removeAttribute("open");
    }
    function setVal(name, value) {
      const field = aiForm.elements[name];
      if (field && value !== undefined && value !== null) field.value = String(value);
    }

    aiBtn.addEventListener("click", async () => {
      clearAiError();
      aiSubmit.disabled = true;
      try {
        const resp = await fetch(apiUrl("/api/detection/config"), { cache: "no-store" });
        const data = await resp.json().catch(() => ({}));
        const cfg = (data && data.config) || {};
        setVal("crop_refresh_seconds", cfg.crop_refresh_seconds ?? 20);
        setVal("crop_queue_size", cfg.crop_queue_size ?? 8);
        setVal("max_width", cfg.max_width ?? 960);
        setVal("face_confidence", cfg.face_confidence ?? 0.65);
        const cropFaces = aiForm.elements["crop_faces"];
        if (cropFaces) cropFaces.checked = cfg.crop_faces !== false;
        const motionGate = aiForm.elements["motion_gate"];
        if (motionGate) motionGate.checked = cfg.motion_gate !== false;
      } catch (_) {
        // abre mesmo assim com defaults
      } finally {
        aiSubmit.disabled = false;
      }
      if (typeof aiDialog.showModal === "function") aiDialog.showModal();
      else aiDialog.setAttribute("open", "");
    });

    aiDialog.querySelectorAll("[data-ai-close]").forEach((btn) => {
      btn.addEventListener("click", closeAi);
    });
    aiDialog.addEventListener("click", (event) => {
      if (event.target === aiDialog) closeAi();
    });

    aiForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      clearAiError();
      const data = new FormData(aiForm);
      const payload = {
        crop_refresh_seconds: Number(data.get("crop_refresh_seconds")),
        crop_queue_size: Number(data.get("crop_queue_size")),
        max_width: Number(data.get("max_width")),
        face_confidence: Number(data.get("face_confidence")),
        crop_faces: !!aiForm.elements["crop_faces"]?.checked,
        motion_gate: !!aiForm.elements["motion_gate"]?.checked,
      };
      aiSubmit.disabled = true;
      aiSubmit.textContent = "Salvando…";
      try {
        const resp = await fetch(apiUrl("/api/detection/config"), {
          method: "POST",
          headers: withCsrf({ "Content-Type": "application/json" }),
          body: JSON.stringify(payload),
        });
        const result = await resp.json().catch(() => ({}));
        if (!resp.ok || !result.ok) {
          showAiError(result.error || `Não foi possível salvar (HTTP ${resp.status}).`);
          return;
        }
        closeAi();
      } catch (_) {
        showAiError("Não foi possível contatar o servidor do visualizador.");
      } finally {
        aiSubmit.disabled = false;
        aiSubmit.textContent = "Salvar ajustes";
      }
    });
  }

  // ------------------------------------------------------------ notificações
  const notifyBtn = document.getElementById("notifications-btn");
  const notifyDialog = document.getElementById("notifications-dialog");
  const notifyForm = document.getElementById("notifications-form");
  const notifyError = document.getElementById("notifications-error");
  const notifySubmit = document.getElementById("notifications-submit");
  const notifyTest = document.getElementById("notifications-test");
  const notifyTestResult = document.getElementById("notifications-test-result");

  if (notifyBtn && notifyDialog && notifyForm && notifySubmit) {
    function showNotifyError(message) {
      if (!notifyError) return;
      notifyError.textContent = message;
      notifyError.hidden = false;
    }
    function clearNotifyError() {
      if (!notifyError) return;
      notifyError.textContent = "";
      notifyError.hidden = true;
    }
    function showNotifyTestResult(message, ok) {
      if (!notifyTestResult) return;
      notifyTestResult.textContent = message;
      notifyTestResult.hidden = false;
      notifyTestResult.classList.toggle("form-success", ok);
      notifyTestResult.classList.toggle("form-error", !ok);
    }
    function clearNotifyTestResult() {
      if (!notifyTestResult) return;
      notifyTestResult.textContent = "";
      notifyTestResult.hidden = true;
      notifyTestResult.classList.remove("form-success", "form-error");
    }
    function closeNotify() {
      clearNotifyError();
      clearNotifyTestResult();
      if (typeof notifyDialog.close === "function" && notifyDialog.open) notifyDialog.close();
      else notifyDialog.removeAttribute("open");
    }
    function notifyVal(name, value) {
      const field = notifyForm.elements[name];
      if (field && value !== undefined && value !== null) field.value = String(value);
    }
    function collectNotifyPayload() {
      const data = new FormData(notifyForm);
      return {
        enabled: !!notifyForm.elements["enabled"]?.checked,
        webhook_url: String(data.get("webhook_url") || "").trim(),
        ntfy_topic: String(data.get("ntfy_topic") || "").trim(),
        ntfy_server: String(data.get("ntfy_server") || "").trim() || "https://ntfy.sh",
        telegram_bot_token: String(data.get("telegram_bot_token") || "").trim(),
        telegram_chat_id: String(data.get("telegram_chat_id") || "").trim(),
        public_url: String(data.get("public_url") || "").trim(),
      };
    }

    notifyBtn.addEventListener("click", async () => {
      clearNotifyError();
      clearNotifyTestResult();
      notifySubmit.disabled = true;
      try {
        const resp = await fetch(apiUrl("/api/notifications/config"), { cache: "no-store" });
        const data = await resp.json().catch(() => ({}));
        const cfg = (data && data.config) || {};
        notifyVal("webhook_url", cfg.webhook_url || "");
        notifyVal("ntfy_topic", cfg.ntfy_topic || "");
        notifyVal("ntfy_server", cfg.ntfy_server || "https://ntfy.sh");
        notifyVal("telegram_bot_token", cfg.telegram_bot_token || "");
        notifyVal("telegram_chat_id", cfg.telegram_chat_id || "");
        notifyVal("public_url", cfg.public_url || "");
        const enabled = notifyForm.elements["enabled"];
        if (enabled) enabled.checked = cfg.enabled === true;
      } catch (_) {
        // abre mesmo assim com os valores já exibidos
      } finally {
        notifySubmit.disabled = false;
      }
      if (typeof notifyDialog.showModal === "function") notifyDialog.showModal();
      else notifyDialog.setAttribute("open", "");
    });

    notifyDialog.querySelectorAll("[data-notify-close]").forEach((btn) => {
      btn.addEventListener("click", closeNotify);
    });
    notifyDialog.addEventListener("click", (event) => {
      if (event.target === notifyDialog) closeNotify();
    });

    notifyForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      clearNotifyError();
      clearNotifyTestResult();
      const payload = collectNotifyPayload();
      notifySubmit.disabled = true;
      notifySubmit.textContent = "Salvando…";
      try {
        const resp = await fetch(apiUrl("/api/notifications/config"), {
          method: "POST",
          headers: withCsrf({ "Content-Type": "application/json" }),
          body: JSON.stringify(payload),
        });
        const result = await resp.json().catch(() => ({}));
        if (!resp.ok || !result.ok) {
          showNotifyError(result.error || `Não foi possível salvar (HTTP ${resp.status}).`);
          return;
        }
        closeNotify();
      } catch (_) {
        showNotifyError("Não foi possível contatar o servidor do visualizador.");
      } finally {
        notifySubmit.disabled = false;
        notifySubmit.textContent = "Salvar notificações";
      }
    });

    if (notifyTest) {
      notifyTest.addEventListener("click", async () => {
        clearNotifyError();
        clearNotifyTestResult();
        const payload = collectNotifyPayload();
        const originalText = notifyTest.textContent;
        notifyTest.disabled = true;
        notifyTest.textContent = "Enviando…";
        try {
          const resp = await fetch(apiUrl("/api/notifications/test"), {
            method: "POST",
            headers: withCsrf({ "Content-Type": "application/json" }),
            body: JSON.stringify(payload),
          });
          const result = await resp.json().catch(() => ({}));
          if (!resp.ok) {
            showNotifyError(result.error || `Não foi possível testar (HTTP ${resp.status}).`);
            return;
          }
          const labels = { webhook: "Webhook", ntfy: "ntfy", telegram: "Telegram" };
          const sent = [];
          const failures = [];
          Object.entries(result.results || {}).forEach(([name, info]) => {
            const label = labels[name] || name;
            if (info && info.ok) {
              sent.push(label);
            } else {
              failures.push(label + ": " + ((info && info.error) || "falhou"));
            }
          });
          if (failures.length) {
            const parts = [];
            if (sent.length) parts.push("Enviado: " + sent.join(", ") + ".");
            parts.push("Falhou em " + failures.join("; "));
            showNotifyTestResult(parts.join(" "), false);
          } else {
            showNotifyTestResult(
              "Teste enviado com sucesso: " + sent.join(", ") + ".",
              true
            );
          }
        } catch (_) {
          showNotifyError("Não foi possível contatar o servidor do visualizador.");
        } finally {
          notifyTest.disabled = false;
          notifyTest.textContent = originalText;
        }
      });
    }
  }
})();
