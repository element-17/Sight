import { Fragment, useEffect, useId, useRef, useState } from "react";
import { api, errorMessage } from "../api";
import { classNames } from "../classes";
import { PLATFORMS, PLATFORM_MAP } from "../platforms";
import { loadPlatformsMeta, openQrLogin } from "../store";
import type {
  Account,
  AccountTest,
  AccountsResponse,
  CredentialStatus,
  WebLoginInfo,
  WebLoginStatus,
} from "../types";
import styles from "./CookieModal.module.css";
import Icon from "./ui/Icon";
import Modal from "./ui/Modal";
const cx = classNames(styles);

const ACTIVE_LOGIN_STATES = new Set(["launching", "waiting_login", "verifying"]);

export default function CookieModal({
  open = false,
  platform = "",
  onClose,
  onSaved,
}: {
  open?: boolean;
  platform?: string;
  onClose: () => void;
  onSaved: () => void;
}) {
  const idPrefix = useId();
  const [selPlatform, setSelPlatform] = useState(platform || PLATFORMS[0].id);
  const [status, setStatus] = useState<CredentialStatus | null>(null),
    [accounts, setAccounts] = useState<AccountsResponse | null>(null),
    [webLoginInfo, setWebLoginInfo] = useState<WebLoginInfo | null>(null);
  const [loadingStatus, setLoadingStatus] = useState(false),
    [saving, setSaving] = useState(false),
    [cookieText, setCookieText] = useState(""),
    [message, setMessage] = useState(""),
    [warningMsg, setWarningMsg] = useState(""),
    [messageIsError, setMessageIsError] = useState(false);
  const [extraName, setExtraName] = useState(""),
    [extraCookie, setExtraCookie] = useState(""),
    [addingAccount, setAddingAccount] = useState(false);
  const [rowBusy, setRowBusy] = useState<Record<string, boolean>>({}),
    [rowTesting, setRowTesting] = useState<Record<string, boolean>>({}),
    [testResults, setTestResults] = useState<
      Record<string, { ok: boolean; text: string }>
    >({});
  const [webLogin, setWebLogin] = useState<WebLoginStatus | null>(null),
    [startingWebLogin, setStartingWebLogin] = useState(false),
    [capturingWebLogin, setCapturingWebLogin] = useState(false);

  const epoch = useRef(0),
    active = useRef(false),
    loginGen = useRef(0),
    pollTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined),
    pollAbort = useRef<AbortController | null>(null),
    activeSessionId = useRef("");
  active.current = open;
  const selected = useRef(selPlatform);
  selected.current = selPlatform;

  const platformName = PLATFORM_MAP[selPlatform]?.name || selPlatform,
    canQrLogin = selPlatform === "qqmusic",
    extraAccounts = (accounts?.accounts || []).filter((a) => !a.primary),
    n = accounts?.pool_size || 0;
  const parallelHint =
    n >= 2
      ? `当前 ${n} 个账号并行查询，批量展开速度约 ×${n}`
      : "添加附加账号后，图谱展开等批量查询将并行进行，速度按账号数提升";
  const HOWTO: Record<string, string> = {
    douyin:
      "备用手动方式：浏览器登录 douyin.com → F12 → Network → 刷新页面 → 复制任意 douyin.com 请求的 Cookie 请求头粘贴到下方",
    xhs: "备用手动方式：浏览器登录 xiaohongshu.com → F12 → Network → 刷新 → 复制任意请求的 Cookie 请求头",
    github:
      "备用手动方式：粘贴 GitHub Personal Access Token（ghp_ 或 github_pat_ 开头，可享 5000 次/小时 API 配额），或粘贴 token=ghp_xxx",
  };
  const howto =
    HOWTO[selPlatform] ||
    "备用手动方式：浏览器登录该平台网页版 → F12 → Network → 刷新页面 → 复制任意请求的 Cookie 请求头粘贴到下方";

  const isWebLoginActive = !!(
    webLogin && ACTIVE_LOGIN_STATES.has(webLogin.status)
  );
  const webLoginUnavailable = webLoginInfo?.available === false;
  const browserLabel = webLoginInfo?.browser_name || "本机浏览器";

  const isCurrent = (version: number) =>
    active.current && epoch.current === version;

  const stopWebLoginPolling = () => {
    clearTimeout(pollTimer.current);
    pollAbort.current?.abort();
    pollAbort.current = null;
  };

  function cancelActiveServerSession() {
    const sid = activeSessionId.current;
    activeSessionId.current = "";
    stopWebLoginPolling();
    if (sid) {
      void api.post("/web-login/cancel", { session_id: sid }).catch(() => {});
    }
  }

  useEffect(() => {
    if (open) setSelPlatform(platform || PLATFORMS[0].id);
  }, [open, platform]);

  async function loadAll(version = epoch.current, signal?: AbortSignal) {
    const pid = selected.current;
    setLoadingStatus(true);
    try {
      const [s, a, info] = await Promise.all([
        api.get<CredentialStatus>(`/credentials/${pid}`, undefined, signal),
        api.get<AccountsResponse>(`/accounts/${pid}`, undefined, signal),
        api
          .get<WebLoginInfo>("/web-login/info", undefined, signal)
          .catch(() => null),
      ]);
      if (!isCurrent(version)) return;
      setStatus(s);
      setAccounts(a);
      if (info && typeof info.available === "boolean") setWebLoginInfo(info);
    } catch (e) {
      if (!isCurrent(version) || signal?.aborted) return;
      setStatus(null);
      setAccounts(null);
      setMessage("加载凭证状态失败：" + errorMessage(e));
      setWarningMsg("");
      setMessageIsError(true);
    } finally {
      if (isCurrent(version) && !signal?.aborted) setLoadingStatus(false);
    }
  }

  useEffect(() => {
    const version = ++epoch.current;
    loginGen.current++;
    cancelActiveServerSession();
    if (!open) return;
    const controller = new AbortController();
    setCookieText("");
    setExtraName("");
    setExtraCookie("");
    setMessage("");
    setWarningMsg("");
    setMessageIsError(false);
    setRowBusy({});
    setRowTesting({});
    setTestResults({});
    setAccounts(null);
    setStatus(null);
    setSaving(false);
    setAddingAccount(false);
    setWebLogin(null);
    setStartingWebLogin(false);
    setCapturingWebLogin(false);
    void loadAll(version, controller.signal);
    return () => {
      epoch.current++;
      loginGen.current++;
      controller.abort();
      cancelActiveServerSession();
    };
  }, [open, selPlatform]);

  // 当用户从独立登录窗口返回 Sight 页面时，立即触发一次状态拉取，消除等待延迟
  useEffect(() => {
    if (!open || !isWebLoginActive || !webLogin?.session_id) return;
    const sessionId = webLogin.session_id;
    const gen = loginGen.current;
    const modalVersion = epoch.current;
    const onReturn = () => {
      if (document.visibilityState === "hidden") return;
      if (activeSessionId.current !== sessionId) return;
      clearTimeout(pollTimer.current);
      void pollWebLogin(sessionId, gen, modalVersion);
    };
    window.addEventListener("focus", onReturn);
    document.addEventListener("visibilitychange", onReturn);
    return () => {
      window.removeEventListener("focus", onReturn);
      document.removeEventListener("visibilitychange", onReturn);
    };
  }, [open, isWebLoginActive, webLogin?.session_id]);

  async function afterChange(version: number) {
    await loadPlatformsMeta();
    if (!isCurrent(version)) return;
    await loadAll(version);
    if (isCurrent(version)) onSaved();
  }

  async function pollWebLogin(
    sessionId: string,
    gen: number,
    modalVersion: number,
  ) {
    if (!isCurrent(modalVersion) || loginGen.current !== gen) return;
    pollAbort.current?.abort();
    const controller = new AbortController();
    pollAbort.current = controller;
    let terminal = false;
    try {
      const s = await api.get<WebLoginStatus>(
        "/web-login/status",
        { session_id: sessionId },
        controller.signal,
      );
      if (
        controller.signal.aborted ||
        !isCurrent(modalVersion) ||
        loginGen.current !== gen
      )
        return;

      if (s.status === "idle") {
        activeSessionId.current = "";
        setWebLogin(null);
        terminal = true;
        return;
      }

      setWebLogin(s);

      if (s.status === "done") {
        terminal = true;
        activeSessionId.current = "";
        stopWebLoginPolling();
        const who = s.login_user?.nickname || s.login_user?.uid || "";
        const roleLabel =
          s.target === "extra"
            ? `附加账号「${s.account_name || who || "新账号"}」`
            : "主账号";
        const countPart = s.cookie_count ? `（已同步 ${s.cookie_count} 个 Cookie）` : "";
        setMessage(
          `${roleLabel}登录成功${who ? `：${who}` : ""}${countPart}`,
        );
        setWarningMsg(s.warning || "");
        setMessageIsError(false);
        if (s.target === "extra") setExtraName("");
        setWebLogin(null);
        await afterChange(modalVersion);
        return;
      }

      if (s.status === "cancelled" || s.status === "error") {
        terminal = true;
        activeSessionId.current = "";
        stopWebLoginPolling();
        setWebLogin(null);
        setMessage(
          s.error ||
            s.stage_text ||
            (s.status === "cancelled" ? "已取消登录" : "登录失败"),
        );
        setWarningMsg("");
        setMessageIsError(s.status === "error");
        return;
      }
    } catch {
      /* 轮询期间偶发网络抖动忽略，下一周期继续 */
    } finally {
      if (
        !terminal &&
        !controller.signal.aborted &&
        isCurrent(modalVersion) &&
        loginGen.current === gen &&
        activeSessionId.current === sessionId
      ) {
        pollTimer.current = setTimeout(
          () => void pollWebLogin(sessionId, gen, modalVersion),
          1200,
        );
      }
    }
  }

  async function startWebLogin(target: "primary" | "extra") {
    if (startingWebLogin || isWebLoginActive || webLoginUnavailable) return;
    const modalVersion = epoch.current;
    const gen = ++loginGen.current;
    stopWebLoginPolling();
    setStartingWebLogin(true);
    setMessage("");
    setWarningMsg("");
    setMessageIsError(false);
    try {
      const s = await api.post<WebLoginStatus>(
        `/web-login/${selPlatform}/start`,
        {
          target,
          name: target === "extra" ? extraName.trim() : "",
        },
      );
      if (!isCurrent(modalVersion) || loginGen.current !== gen) {
        if (s?.session_id) {
          void api
            .post("/web-login/cancel", { session_id: s.session_id })
            .catch(() => {});
        }
        return;
      }
      activeSessionId.current = s.session_id;
      setWebLogin(s);
      pollTimer.current = setTimeout(
        () => void pollWebLogin(s.session_id, gen, modalVersion),
        900,
      );
    } catch (e) {
      if (isCurrent(modalVersion) && loginGen.current === gen) {
        setMessage("启动登录窗口失败：" + errorMessage(e));
        setWarningMsg("");
        setMessageIsError(true);
      }
    } finally {
      if (isCurrent(modalVersion)) setStartingWebLogin(false);
    }
  }

  async function captureWebLoginNow() {
    const sid = activeSessionId.current;
    if (!sid || capturingWebLogin) return;
    const modalVersion = epoch.current;
    const gen = loginGen.current;
    setCapturingWebLogin(true);
    try {
      const s = await api.post<WebLoginStatus>("/web-login/capture", {
        session_id: sid,
      });
      if (isCurrent(modalVersion) && loginGen.current === gen) {
        setWebLogin(s);
        clearTimeout(pollTimer.current);
        pollTimer.current = setTimeout(
          () => void pollWebLogin(sid, gen, modalVersion),
          500,
        );
      }
    } catch (e) {
      if (isCurrent(modalVersion)) {
        setMessage("读取登录状态失败：" + errorMessage(e));
        setWarningMsg("");
        setMessageIsError(true);
      }
    } finally {
      if (isCurrent(modalVersion)) setCapturingWebLogin(false);
    }
  }

  async function cancelWebLogin() {
    const sid = activeSessionId.current;
    loginGen.current++;
    activeSessionId.current = "";
    stopWebLoginPolling();
    setWebLogin(null);
    setCapturingWebLogin(false);
    if (sid) {
      try {
        await api.post("/web-login/cancel", { session_id: sid });
      } catch {
        /* ignore */
      }
    }
    setMessage("已取消登录");
    setWarningMsg("");
    setMessageIsError(false);
  }

  async function save() {
    const raw = cookieText.trim(),
      version = epoch.current;
    if (!raw || saving) return;
    setSaving(true);
    setMessage("");
    setWarningMsg("");
    try {
      await api.post(`/credentials/${selPlatform}`, { cookie: raw });
      if (!isCurrent(version)) return;
      setCookieText("");
      setMessage("主账号已保存");
      setMessageIsError(false);
      await afterChange(version);
    } catch (e) {
      if (isCurrent(version)) {
        setMessage("保存失败：" + errorMessage(e));
        setMessageIsError(true);
      }
    } finally {
      if (isCurrent(version)) setSaving(false);
    }
  }

  async function addAccount() {
    const raw = extraCookie.trim(),
      version = epoch.current;
    if (!raw || addingAccount) return;
    setAddingAccount(true);
    setMessage("");
    setWarningMsg("");
    try {
      await api.post(`/accounts/${selPlatform}`, {
        cookie: raw,
        name: extraName.trim(),
      });
      if (!isCurrent(version)) return;
      setExtraName("");
      setExtraCookie("");
      setMessage("附加账号已添加");
      setMessageIsError(false);
      await afterChange(version);
    } catch (e) {
      if (isCurrent(version)) {
        setMessage("添加失败：" + errorMessage(e));
        setMessageIsError(true);
      }
    } finally {
      if (isCurrent(version)) setAddingAccount(false);
    }
  }

  async function accountAction(a: Account, remove = false) {
    if (rowBusy[a.id]) return;
    if (remove && !confirm(`确定删除附加账号「${a.name}」？`)) return;
    const version = epoch.current;
    setRowBusy((s) => ({ ...s, [a.id]: true }));
    try {
      if (remove) await api.del(`/accounts/${selPlatform}/${a.id}`);
      else
        await api.post(`/accounts/${selPlatform}/${a.id}`, {
          enabled: !a.enabled,
        });
      await afterChange(version);
    } catch (e) {
      if (isCurrent(version)) {
        setMessage((remove ? "删除失败：" : "操作失败：") + errorMessage(e));
        setWarningMsg("");
        setMessageIsError(true);
      }
    } finally {
      if (isCurrent(version)) setRowBusy((s) => ({ ...s, [a.id]: false }));
    }
  }
  const toggleAccount = (a: Account) => accountAction(a),
    delAccount = (a: Account) => accountAction(a, true);

  async function testAccount(a: Pick<Account, "id">) {
    const id = a.id,
      version = epoch.current;
    if (rowTesting[id]) return;
    setRowTesting((s) => ({ ...s, [id]: true }));
    try {
      const r = await api.post<AccountTest>(
        `/accounts/${selPlatform}/${id}/test`,
      );
      if (!isCurrent(version)) return;
      const who = r.login_user?.nickname || r.login_user?.uid || "";
      let text = r.ok
        ? `可用${who ? `（登录：${who}）` : ""} · ${r.latency_ms}ms`
        : "不可用" + (r.error ? `：${r.error}` : "");
      if (r.ok && r.warning) text += `，注意：${r.warning}`;
      setTestResults((s) => ({ ...s, [id]: { ok: !!r.ok, text } }));
    } catch (e) {
      if (isCurrent(version))
        setTestResults((s) => ({
          ...s,
          [id]: { ok: false, text: "测试失败：" + errorMessage(e) },
        }));
    } finally {
      if (isCurrent(version)) setRowTesting((s) => ({ ...s, [id]: false }));
    }
  }

  function qrLogin() {
    cancelActiveServerSession();
    onClose();
    openQrLogin();
  }

  function handleClose() {
    cancelActiveServerSession();
    onClose();
  }

  const platformSelectId = `${idPrefix}-platform`;
  const primaryHowtoId = `${idPrefix}-howto`;
  const primaryCookieId = `${idPrefix}-primary-cookie`;
  const extraNameId = `${idPrefix}-extra-name`;
  const extraCookieId = `${idPrefix}-extra-cookie`;
  const extraTipId = `${idPrefix}-extra-tip`;

  return (
    <>
      <Modal
        open={open}
        title={`配置 ${platformName} 账号`}
        width={640}
        onClose={handleClose}
      >
        <div className={cx("ck-platform-row")}>
          <label htmlFor={platformSelectId} className={cx("ck-platform-label")}>
            {"平台"}
          </label>
          <select
            id={platformSelectId}
            value={selPlatform}
            className={cx("ck-platform-select")}
            onChange={(event) => {
              setSelPlatform(event.currentTarget.value);
            }}
          >
            {PLATFORMS.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </select>
        </div>

        <div className={cx("ck-section-title")}>
          <Icon name="user" size={13}></Icon>
          {" 主账号 "}
          <span className={cx("ck-section-note")}>
            {"历史记录等私有数据固定使用主账号"}
          </span>
        </div>

        <div className={cx("ck-status")}>
          {loadingStatus ? (
            <Fragment>
              <span className={cx("spinner spinner-sm")}></span>
              {"读取凭证状态…"}
            </Fragment>
          ) : status?.has_credential ? (
            <Fragment>
              <Icon name="check" size={13} className={cx("ck-ok")}></Icon>
              {" 已配置凭证（"}
              {status.cookie_keys.length}
              {" 个字段，保存于 credentials/accounts.json） "}
              <button
                type="button"
                disabled={rowTesting["primary"]}
                className={cx("btn btn-sm ck-status-btn")}
                onClick={() => {
                  testAccount({ id: "primary" });
                }}
              >
                {rowTesting["primary"] ? (
                  <span className={cx("spinner spinner-sm")}></span>
                ) : null}
                {rowTesting["primary"] ? "测试中" : "测试可用性"}
              </button>
            </Fragment>
          ) : (
            <Fragment>
              <Icon name="alert" size={13} className={cx("ck-miss")}></Icon>
              {" 未登录 —— 点击下方按钮跳转原站登录即可启用 "}
            </Fragment>
          )}
        </div>

        {testResults["primary"] ? (
          <p
            className={cx("ck-test-result", {
              "ck-test-err": !testResults["primary"].ok,
            })}
          >
            {testResults["primary"].text}
          </p>
        ) : null}

        <div
          className={cx("ck-login-card", {
            "ck-login-card-active": isWebLoginActive,
          })}
        >
          {isWebLoginActive && webLogin ? (
            <Fragment>
              <div className={cx("ck-login-stage")} role="status" aria-live="polite">
                <span className={cx("spinner spinner-sm")}></span>
                <span>
                  {webLogin.target === "extra" ? "附加账号登录中：" : "主账号登录中："}
                  {webLogin.stage_text || "等待在弹出的原站窗口完成登录…"}
                </span>
              </div>
              {webLogin.hint ? (
                <p className={cx("ck-login-hint")}>{webLogin.hint}</p>
              ) : null}
              <div className={cx("ck-login-row")}>
                <button
                  type="button"
                  disabled={
                    capturingWebLogin || webLogin.status === "verifying"
                  }
                  className={cx("btn btn-sm btn-primary")}
                  onClick={() => {
                    void captureWebLoginNow();
                  }}
                >
                  {capturingWebLogin ? (
                    <span className={cx("spinner spinner-sm")}></span>
                  ) : null}
                  {"我已登录，立即读取"}
                </button>
                <button
                  type="button"
                  className={cx("btn btn-sm")}
                  onClick={() => {
                    void cancelWebLogin();
                  }}
                >
                  {"取消登录"}
                </button>
              </div>
            </Fragment>
          ) : (
            <Fragment>
              <div className={cx("ck-login-row")}>
                <button
                  type="button"
                  disabled={startingWebLogin || webLoginUnavailable}
                  className={cx("btn btn-primary")}
                  onClick={() => {
                    void startWebLogin("primary");
                  }}
                >
                  {startingWebLogin ? (
                    <span className={cx("spinner spinner-sm")}></span>
                  ) : (
                    <Icon name="external" size={13}></Icon>
                  )}
                  {startingWebLogin
                    ? "正在打开登录窗口…"
                    : `跳转 ${platformName} 登录`}
                </button>
                {canQrLogin ? (
                  <button
                    type="button"
                    disabled={saving || startingWebLogin}
                    className={cx("btn")}
                    onClick={qrLogin}
                  >
                    <Icon name="scan" size={13}></Icon>
                    {" 扫码查关注 "}
                  </button>
                ) : null}
              </div>
              {webLoginUnavailable && webLoginInfo?.unavailable_reason ? (
                <p className={cx("ck-login-unavailable")}>
                  {webLoginInfo.unavailable_reason}
                </p>
              ) : (
                <p className={cx("ck-login-desc")}>
                  {`使用 ${browserLabel} 弹出独立隔离窗口直达 ${platformName} 原登录页，完成登录后窗口自动关闭并返回生效。`}
                </p>
              )}
            </Fragment>
          )}
        </div>

        {message ? (
          <p
            role={messageIsError ? "alert" : "status"}
            aria-live={messageIsError ? "assertive" : "polite"}
            className={cx("ck-msg", { "ck-msg-err": messageIsError })}
          >
            {message}
          </p>
        ) : null}
        {warningMsg ? (
          <p className={cx("ck-msg-warn")}>{warningMsg}</p>
        ) : null}

        <details
          className={cx("ck-manual")}
          open={webLoginUnavailable ? true : undefined}
        >
          <summary className={cx("ck-manual-summary")}>
            {"手动粘贴 Cookie / Token（备用）"}
          </summary>
          <p id={primaryHowtoId} className={cx("ck-howto")}>
            {howto}
          </p>
          {selPlatform === "github" ? (
            <a
              href="https://github.com/settings/tokens/new"
              target="_blank"
              rel="noopener noreferrer"
              className={cx("ck-gh-link")}
            >
              {"前往 GitHub 创建 Personal Access Token ↗"}
            </a>
          ) : null}
          <label htmlFor={primaryCookieId} className={cx("visually-hidden")}>
            {`${platformName} 主账号 Cookie 或 Token`}
          </label>
          <textarea
            id={primaryCookieId}
            aria-describedby={primaryHowtoId}
            value={cookieText}
            rows={4}
            spellCheck={false}
            placeholder="把复制的 Cookie 或 Token 粘贴到这里（格式：k=v; k2=v2; ...）"
            className={cx("ck-input")}
            onChange={(event) => {
              setCookieText(event.currentTarget.value);
            }}
          ></textarea>
          <div className={cx("ck-actions")}>
            <span className={cx("ck-spacer")}></span>
            <button
              type="button"
              className={cx("btn")}
              onClick={handleClose}
            >
              {"取消"}
            </button>
            <button
              type="button"
              disabled={saving || !cookieText.trim()}
              className={cx("btn btn-primary")}
              onClick={() => {
                void save();
              }}
            >
              {saving ? (
                <span className={cx("spinner spinner-sm")}></span>
              ) : null}
              {saving ? "保存中" : "保存为主账号"}
            </button>
          </div>
        </details>

        <div className={cx("ck-divider")}></div>

        <div className={cx("ck-section-title")}>
          <Icon name="users" size={13}></Icon>
          {" 附加账号 "}
          <span className={cx("ck-section-note")}>{parallelHint}</span>
        </div>

        {extraAccounts.length ? (
          <div className={cx("ck-accounts")}>
            {extraAccounts.map((a) => (
              <div
                key={a.id}
                className={cx("ck-acc-row", { "ck-acc-disabled": !a.enabled })}
              >
                <div className={cx("ck-acc-main")}>
                  <div className={cx("ck-acc-name")}>
                    {a.name}{" "}
                    {!a.enabled ? (
                      <span className={cx("ck-badge ck-badge-off")}>
                        {"已停用"}
                      </span>
                    ) : null}
                  </div>
                  <div className={cx("ck-acc-meta")}>
                    {a.has_credential
                      ? `Cookie ${a.cookie_keys.length} 个字段`
                      : "未配置 Cookie"}
                  </div>
                  {testResults[a.id] ? (
                    <div
                      className={cx("ck-acc-test", {
                        "ck-test-err": !testResults[a.id].ok,
                      })}
                    >
                      {testResults[a.id].text}
                    </div>
                  ) : null}
                </div>
                <div className={cx("ck-acc-ops")}>
                  <button
                    type="button"
                    disabled={rowTesting[a.id]}
                    className={cx("btn btn-sm")}
                    onClick={() => {
                      void testAccount(a);
                    }}
                  >
                    {rowTesting[a.id] ? (
                      <span className={cx("spinner spinner-sm")}></span>
                    ) : null}
                    {rowTesting[a.id] ? "测试中" : "测试"}
                  </button>
                  <button
                    type="button"
                    disabled={rowBusy[a.id]}
                    className={cx("btn btn-sm")}
                    onClick={() => {
                      void toggleAccount(a);
                    }}
                  >
                    {a.enabled ? "停用" : "启用"}
                  </button>
                  <button
                    type="button"
                    aria-label={`删除附加账号 ${a.name}`}
                    disabled={rowBusy[a.id]}
                    className={cx("btn btn-sm ck-del")}
                    onClick={() => {
                      void delAccount(a);
                    }}
                  >
                    <Icon name="trash" size={12}></Icon>
                  </button>
                </div>
              </div>
            ))}
          </div>
        ) : (
          <p className={cx("ck-empty")}>
            {"还没有附加账号，可点击下方「跳转登录添加」或粘贴另一个账号的 Cookie 开启并行查询"}
          </p>
        )}

        <div className={cx("ck-add")}>
          <div className={cx("ck-add-row")}>
            <label htmlFor={extraNameId} className={cx("visually-hidden")}>
              {"附加账号备注名"}
            </label>
            <input
              id={extraNameId}
              value={extraName}
              placeholder="备注名（可选，如：小号1）"
              className={cx("ck-name-input")}
              onChange={(event) => {
                setExtraName(event.currentTarget.value);
              }}
            ></input>
            <button
              type="button"
              disabled={
                startingWebLogin || isWebLoginActive || webLoginUnavailable
              }
              className={cx("btn")}
              onClick={() => {
                void startWebLogin("extra");
              }}
            >
              {"跳转登录添加"}
            </button>
          </div>
          <label htmlFor={extraCookieId} className={cx("visually-hidden")}>
            {"附加账号 Cookie"}
          </label>
          <textarea
            id={extraCookieId}
            aria-describedby={extraTipId}
            value={extraCookie}
            rows={3}
            spellCheck={false}
            placeholder="粘贴另一个账号的 Cookie，添加后与主账号并行查询"
            className={cx("ck-input")}
            onChange={(event) => {
              setExtraCookie(event.currentTarget.value);
            }}
          ></textarea>
          <div className={cx("ck-add-actions")}>
            <span id={extraTipId} className={cx("ck-add-tip")}>
              {
                "附加账号仅用于公开数据加速（搜索/关注/粉丝/互查），不会影响主账号的历史记录"
              }
            </span>
            <button
              type="button"
              disabled={addingAccount || !extraCookie.trim()}
              className={cx("btn btn-primary")}
              onClick={() => {
                void addAccount();
              }}
            >
              {addingAccount ? (
                <span className={cx("spinner spinner-sm")}></span>
              ) : null}
              {" 添加账号 "}
            </button>
          </div>
        </div>
      </Modal>
    </>
  );
}
