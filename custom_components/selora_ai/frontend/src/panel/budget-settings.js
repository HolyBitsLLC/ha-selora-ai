import { html } from "lit";

import { textInput } from "./settings-inputs.js";

function _num(value, fallback = 0) {
  if (value === "" || value === null || value === undefined) return fallback;
  const parsed = Number(value);
  return Number.isFinite(parsed) && parsed >= 0 ? parsed : fallback;
}

function _budgetPayload(config) {
  const pacing = Math.max(
    5,
    Math.min(3600, Math.round(_num(config.budget_soft_pacing_seconds, 60))),
  );
  return {
    budget_enabled: config.budget_enabled === true,
    budget_daily_usd: _num(config.budget_daily_usd, 0),
    budget_monthly_usd: _num(config.budget_monthly_usd, 0),
    budget_daily_tokens: Math.round(_num(config.budget_daily_tokens, 0)),
    budget_monthly_tokens: Math.round(_num(config.budget_monthly_tokens, 0)),
    budget_daily_mode: config.budget_daily_mode === "hard" ? "hard" : "soft",
    budget_monthly_mode:
      config.budget_monthly_mode === "soft" ? "soft" : "hard",
    budget_exempt_local: config.budget_exempt_local !== false,
    budget_soft_pacing_seconds: pacing,
  };
}

export async function saveBudgetSettings(host) {
  if (!host?._config || host._savingBudgetConfig) return;
  host._savingBudgetConfig = true;
  host.requestUpdate();
  try {
    await host.hass.callWS({
      type: "selora_ai/update_config",
      config: _budgetPayload(host._config),
    });
    await host._loadConfig();
    // Refresh the usage page's live budget card if it is open/cached.
    host._loadUsageStats?.();
    host._showToast?.(
      host._t("settings_budget_saved", "LLM budget settings saved."),
      "success",
    );
  } catch (err) {
    host._showToast?.(
      `${host._t("settings_budget_save_failed", "Failed to save budget")}: ${err.message || err}`,
      "error",
    );
  } finally {
    host._savingBudgetConfig = false;
    host.requestUpdate();
  }
}

function _renderModeSelect(host, key, label) {
  const value = host._config[key] === "hard" ? "hard" : "soft";
  return html`
    <div class="form-group" style="margin-bottom:0;">
      <label>${label}</label>
      <select
        class="form-select"
        .value=${value}
        @change=${(e) => host._updateConfig(key, e.target.value)}
      >
        <option value="soft">
          ${host._t(
            "settings_budget_mode_soft",
            "Soft — warn + pace background calls",
          )}
        </option>
        <option value="hard">
          ${host._t("settings_budget_mode_hard", "Hard — block cloud calls")}
        </option>
      </select>
    </div>
  `;
}

function _renderPeriodFields(host, period) {
  const isDaily = period === "daily";
  const label = isDaily
    ? host._t("settings_budget_daily_heading", "Daily")
    : host._t("settings_budget_monthly_heading", "Monthly");
  const usdKey = isDaily ? "budget_daily_usd" : "budget_monthly_usd";
  const tokensKey = isDaily ? "budget_daily_tokens" : "budget_monthly_tokens";
  const modeKey = isDaily ? "budget_daily_mode" : "budget_monthly_mode";
  return html`
    <div
      style="border:1px solid var(--divider-color);border-radius:10px;padding:12px;display:flex;flex-direction:column;gap:12px;"
    >
      <strong style="font-size:13px;">${label}</strong>
      <div style="display:flex;gap:12px;flex-wrap:wrap;">
        <div style="flex:1;min-width:140px;">
          ${textInput({
            label: host._t(
              "settings_budget_usd_label",
              "USD limit (0 = unlimited)",
            ),
            type: "number",
            value: host._config[usdKey] ?? 0,
            oninput: (e) =>
              host._updateConfig(
                usdKey,
                e.target.value === "" ? 0 : Number(e.target.value),
              ),
          })}
        </div>
        <div style="flex:1;min-width:140px;">
          ${textInput({
            label: host._t(
              "settings_budget_tokens_label",
              "Token limit (0 = unlimited)",
            ),
            type: "number",
            value: host._config[tokensKey] ?? 0,
            oninput: (e) =>
              host._updateConfig(
                tokensKey,
                e.target.value === "" ? 0 : Number(e.target.value),
              ),
          })}
        </div>
      </div>
      ${_renderModeSelect(
        host,
        modeKey,
        host._t("settings_budget_enforcement_label", "When reached"),
      )}
    </div>
  `;
}

export function renderBudgetSettings(host) {
  const config = host._config || {};
  const enabled = config.budget_enabled === true;
  return html`
    <div class="section-card settings-section">
      <div class="section-card-header section-card-header--with-action">
        <h3>${host._t("settings_budget_heading", "LLM Budget")}</h3>
        <button
          class="section-card-action"
          @click=${() => {
            host._setActiveTab("usage");
            host._loadUsageStats?.();
            host.requestUpdate();
          }}
        >
          <ha-icon icon="mdi:chart-line-variant"></ha-icon>
          <span>${host._t("settings_budget_usage_link", "Budget usage")}</span>
          <ha-icon
            icon="mdi:chevron-right"
            class="section-card-action-chevron"
          ></ha-icon>
        </button>
      </div>
      <p class="section-card-subtitle">
        ${host._t(
          "settings_budget_desc",
          "Cap cloud LLM spend and/or tokens per local day and calendar month. Soft limits warn and pace background work; hard limits block cloud calls. Local providers (Ollama / Selora AI Local) are exempt by default.",
        )}
      </p>
      <div class="service-row">
        <div class="service-label-group">
          <label
            >${host._t(
              "settings_budget_enabled_label",
              "Enforce LLM budgets",
            )}</label
          >
          <span class="service-desc"
            >${host._t(
              "settings_budget_enabled_desc",
              "Off by default; usage is still tracked when off.",
            )}</span
          >
        </div>
        <ha-switch
          .checked=${enabled}
          @change=${(e) =>
            host._updateConfig("budget_enabled", e.target.checked)}
        ></ha-switch>
      </div>
      ${
        enabled
          ? html`
              <div class="service-details">
                <div
                  style="display:flex;gap:12px;flex-wrap:wrap;align-items:flex-start;"
                >
                  <div style="flex:1;min-width:240px;">
                    ${_renderPeriodFields(host, "daily")}
                  </div>
                  <div style="flex:1;min-width:240px;">
                    ${_renderPeriodFields(host, "monthly")}
                  </div>
                </div>
                <div class="service-row" style="margin-top:12px;">
                  <div class="service-label-group">
                    <label
                      >${host._t(
                        "settings_budget_exempt_local_label",
                        "Exempt local providers & do not count them",
                      )}</label
                    >
                    <span class="service-desc"
                      >${host._t(
                        "settings_budget_exempt_local_desc",
                        "Ollama and Selora AI Local keep working even when a cloud budget is exceeded.",
                      )}</span
                    >
                  </div>
                  <ha-switch
                    .checked=${config.budget_exempt_local !== false}
                    @change=${(e) =>
                      host._updateConfig(
                        "budget_exempt_local",
                        e.target.checked,
                      )}
                  ></ha-switch>
                </div>
                <div
                  class="form-group"
                  style="width:190px;margin-top:12px;margin-bottom:0;"
                >
                  ${textInput({
                    label: host._t(
                      "settings_budget_pacing_label",
                      "Soft-limit pacing (s)",
                    ),
                    type: "number",
                    value: config.budget_soft_pacing_seconds ?? 60,
                    oninput: (e) =>
                      host._updateConfig(
                        "budget_soft_pacing_seconds",
                        e.target.value === "" ? 60 : Number(e.target.value),
                      ),
                  })}
                </div>
                <p class="section-card-subtitle" style="margin-top:10px;">
                  ${host._t(
                    "settings_budget_pacing_help",
                    "After a soft limit is hit, background calls wait at least this long, doubling up to 1 hour between calls. Interactive chat stays available until a hard limit is reached.",
                  )}
                </p>
              </div>
            `
          : ""
      }
      <div class="card-save-bar">
        <button
          class="btn btn-primary"
          @click=${() => saveBudgetSettings(host)}
          ?disabled=${host._savingBudgetConfig}
        >
          ${
            host._savingBudgetConfig
              ? host._t("settings_saving_label", "Saving…")
              : host._t("settings_save_button", "Save")
          }
        </button>
      </div>
    </div>
  `;
}
