// The ``proxy`` block: form state, YAML output, import and validation.
//
// Mirrors tgdcfs/net/proxy.py. A value is written as a plain URL when
// that is enough, and as a mapping (url + password_env/secret_file/
// ca_file/...) when a password or secret comes from elsewhere or the TLS
// check of an https proxy is changed.

export type ProxyScheme =
  | "socks5h"
  | "socks5"
  | "socks4"
  | "http"
  | "https"
  | "mtproto";

export const PROXY_SCHEMES: readonly ProxyScheme[] = [
  "socks5h",
  "socks5",
  "socks4",
  "http",
  "https",
  "mtproto",
];

export type ProxyService = "telegram" | "discord" | "github" | "gitlab";
export const PROXY_SERVICES: readonly ProxyService[] = [
  "telegram",
  "discord",
  "github",
  "gitlab",
];

// "default": use proxy.default (key left out); "direct": no proxy, also
// when a default is set; "custom": the fields below.
export type ProxyMode = "default" | "direct" | "custom";
export type CredentialSource = "inline" | "env" | "file";

export interface ProxyEntry {
  mode: ProxyMode;
  scheme: ProxyScheme;
  host: string;
  port: string;
  username: string;
  password_source: CredentialSource;
  password: string;
  password_env: string;
  password_file: string;
  secret_source: CredentialSource;
  secret: string;
  secret_env: string;
  secret_file: string;
  ca_file: string;
  verify: boolean;
}

export interface ProxySettings {
  // UI only: off leaves the whole block out.
  enabled: boolean;
  default: ProxyEntry;
  telegram: ProxyEntry;
  discord: ProxyEntry;
  github: ProxyEntry;
  gitlab: ProxyEntry;
}

export const newProxyEntry = (mode: ProxyMode): ProxyEntry => ({
  mode,
  scheme: "socks5h",
  host: "",
  port: "",
  username: "",
  password_source: "inline",
  password: "",
  password_env: "",
  password_file: "",
  secret_source: "inline",
  secret: "",
  secret_env: "",
  secret_file: "",
  ca_file: "",
  verify: true,
});

export const defaultProxySettings = (): ProxySettings => ({
  enabled: false,
  default: newProxyEntry("direct"),
  telegram: newProxyEntry("default"),
  discord: newProxyEntry("default"),
  github: newProxyEntry("default"),
  gitlab: newProxyEntry("default"),
});

// -- MTProxy secrets ---------------------------------------------------------

const hexToBytes = (hex: string): number[] | null => {
  if (hex.length % 2 !== 0 || !/^[0-9a-fA-F]*$/.test(hex)) return null;
  const bytes: number[] = [];
  for (let i = 0; i < hex.length; i += 2) {
    bytes.push(parseInt(hex.slice(i, i + 2), 16));
  }
  return bytes;
};

const base64ToBytes = (value: string): number[] | null => {
  const normal = value.replace(/-/g, "+").replace(/_/g, "/");
  if (!/^[A-Za-z0-9+/]*={0,2}$/.test(normal)) return null;
  try {
    const padded = normal + "=".repeat((4 - (normal.length % 4)) % 4);
    return Array.from(atob(padded), (c) => c.charCodeAt(0));
  } catch {
    return null;
  }
};

// The server's check (normalize_mtproxy_secret): 16 bytes, or 17 bytes
// starting with 0xdd. Fake-TLS (0xee) secrets are not supported.
export const mtproxySecretError = (raw: string): string | null => {
  const value = raw.trim();
  if (value === "") return "The MTProxy secret is required";
  const candidates = [hexToBytes(value), base64ToBytes(value)].filter(
    (b): b is number[] => b !== null
  );
  if (candidates.length === 0) return "Neither hex nor base64";
  // A reading with a valid length wins over one that merely starts with
  // 0xee, so a hex-looking base64 secret is not taken for fake-TLS.
  const bytes =
    candidates.find((b) => b.length === 16 || b.length === 17) ??
    candidates.find((b) => b[0] === 0xee) ??
    candidates[0];
  if (bytes[0] === 0xee) {
    return "Fake-TLS secrets (starting with 'ee') are not supported; ask for a 'dd' secret";
  }
  if (bytes.length === 16) return null;
  if (bytes.length === 17 && bytes[0] === 0xdd) return null;
  return `Expected 16 bytes, or 17 bytes starting with 'dd' (got ${bytes.length})`;
};

// One query parameter, like URLSearchParams.get but keeping '+' literal:
// URLSearchParams turns '+' into a space, which breaks base64 secrets.
// The server parses the query the same way.
const queryParam = (query: string, key: string): string | null => {
  for (const pair of query.split("&")) {
    const eq = pair.indexOf("=");
    const name = eq < 0 ? pair : pair.slice(0, eq);
    const value = eq < 0 ? "" : pair.slice(eq + 1);
    if (!value) continue;
    try {
      if (decodeURIComponent(name) === key) return decodeURIComponent(value);
    } catch {
      if (name === key) return value;
    }
  }
  return null;
};

// A pasted t.me/proxy or tg://proxy link, as Telegram hands them out.
export const parseMTProxyLink = (
  link: string
): { host: string; port: string; secret: string } | null => {
  const text = link.trim();
  const match = text.match(
    /^(?:tg:\/\/proxy|https?:\/\/(?:www\.)?(?:t|telegram)\.me\/proxy\/?)\?(.*)$/i
  );
  if (!match) return null;
  const host = queryParam(match[1], "server");
  const port = queryParam(match[1], "port");
  const secret = queryParam(match[1], "secret");
  if (!host || !port || !secret) return null;
  return { host, port, secret };
};

// -- validation ---------------------------------------------------------------

export interface ProxyErrors {
  host?: string;
  port?: string;
  username?: string;
  password?: string;
  secret?: string;
  scheme?: string;
}

// The proxy a service ends up with: its own, the default, or none.
export const effectiveProxy = (
  settings: ProxySettings,
  service: ProxyService
): ProxyEntry | null => {
  if (!settings.enabled) return null;
  const entry = settings[service];
  if (entry.mode === "custom") return entry;
  if (entry.mode === "direct") return null;
  return settings.default.mode === "custom" ? settings.default : null;
};

export const proxyEntryErrors = (
  entry: ProxyEntry,
  where: "default" | ProxyService,
  telegramLib: "pyrogram" | "telethon"
): ProxyErrors => {
  const errors: ProxyErrors = {};
  if (entry.mode !== "custom") return errors;
  if (entry.host.trim() === "") errors.host = "Host is required";
  const port = Number(entry.port);
  if (entry.port.trim() === "" || !Number.isInteger(port)) {
    errors.port = "Port is required";
  } else if (port < 1 || port > 65535) {
    errors.port = "1 to 65535";
  }

  if (entry.scheme === "mtproto") {
    if (where !== "telegram") {
      errors.scheme = "An MTProxy can only carry Telegram traffic";
    }
    if (entry.secret_source === "inline") {
      const secret = mtproxySecretError(entry.secret);
      if (secret) errors.secret = secret;
    } else if (credentialValue(entry, "secret").trim() === "") {
      errors.secret = "Required";
    }
  } else {
    const hasPassword =
      entry.password_source === "inline"
        ? entry.password !== ""
        : credentialValue(entry, "password").trim() !== "";
    if (hasPassword && entry.username.trim() === "") {
      errors.username = "A password needs a user name";
    }
    if (hasPassword && entry.scheme === "socks4") {
      // The password field is hidden for SOCKS4, so the error goes on the
      // visible user id field.
      errors.username = "SOCKS4 has no password, only a user id; remove the password";
    }
  }

  if (
    where === "telegram" &&
    telegramLib === "pyrogram" &&
    (entry.scheme === "https" || entry.scheme === "mtproto")
  ) {
    errors.scheme = `${entry.scheme} for Telegram needs the Telethon library`;
  }
  return errors;
};

// Pyrofork cannot use an https proxy; true when Telegram would inherit one
// from the default.
const telegramInheritsUnsupportedDefault = (
  settings: ProxySettings,
  telegramLib: "pyrogram" | "telethon"
): boolean =>
  effectiveProxy(settings, "telegram") === settings.default &&
  telegramLib === "pyrogram" &&
  settings.default.scheme === "https";

// Errors of the whole block, including a default that reaches Telegram
// on Pyrofork.
export const proxySettingsErrors = (
  settings: ProxySettings,
  telegramLib: "pyrogram" | "telethon"
): Record<"default" | ProxyService, ProxyErrors> => {
  const result = {
    default: proxyEntryErrors(settings.default, "default", telegramLib),
    telegram: proxyEntryErrors(settings.telegram, "telegram", telegramLib),
    discord: proxyEntryErrors(settings.discord, "discord", telegramLib),
    github: proxyEntryErrors(settings.github, "github", telegramLib),
    gitlab: proxyEntryErrors(settings.gitlab, "gitlab", telegramLib),
  };
  if (settings.enabled && telegramInheritsUnsupportedDefault(settings, telegramLib)) {
    result.default.scheme =
      "https reaches Telegram through the default, which needs Telethon; set Telegram to direct or its own proxy";
  }
  return result;
};

export const hasProxyErrors = (
  errors: Record<string, ProxyErrors>
): boolean =>
  Object.values(errors).some((e) => Object.keys(e).length > 0);

// -- YAML output --------------------------------------------------------------

const credentialValue = (
  entry: ProxyEntry,
  kind: "password" | "secret"
): string => {
  const source = kind === "password" ? entry.password_source : entry.secret_source;
  if (source === "env") return kind === "password" ? entry.password_env : entry.secret_env;
  if (source === "file") return kind === "password" ? entry.password_file : entry.secret_file;
  return kind === "password" ? entry.password : entry.secret;
};

const hostPart = (host: string): string => {
  const h = host.trim();
  return h.includes(":") && !h.startsWith("[") ? `[${h}]` : h;
};

export const proxyEntryToYaml = (entry: ProxyEntry): string | Record<string, unknown> => {
  const base = `${entry.scheme}://`;
  const address = `${hostPart(entry.host)}:${entry.port.trim()}`;
  const extra: Record<string, unknown> = {};

  if (entry.scheme === "mtproto") {
    if (entry.secret_source === "inline") {
      return `${base}${address}?secret=${encodeURIComponent(entry.secret.trim())}`;
    }
    extra[entry.secret_source === "env" ? "secret_env" : "secret_file"] =
      credentialValue(entry, "secret").trim();
    return { url: `${base}${address}`, ...extra };
  }

  let auth = "";
  if (entry.username.trim() !== "") {
    auth = encodeURIComponent(entry.username.trim());
    if (entry.password_source === "inline" && entry.password !== "") {
      auth += ":" + encodeURIComponent(entry.password);
    }
    auth += "@";
  }
  if (entry.password_source !== "inline" && credentialValue(entry, "password").trim()) {
    extra[entry.password_source === "env" ? "password_env" : "password_file"] =
      credentialValue(entry, "password").trim();
  }
  if (entry.scheme === "https") {
    if (entry.ca_file.trim() !== "") extra.ca_file = entry.ca_file.trim();
    if (!entry.verify) extra.verify = false;
  }
  const url = `${base}${auth}${address}`;
  return Object.keys(extra).length > 0 ? { url, ...extra } : url;
};

// Entries the form marks as invalid are left out, as incomplete stores
// are; the form shows why.
export const proxySettingsToYaml = (
  settings: ProxySettings,
  telegramLib: "pyrogram" | "telethon"
): Record<string, unknown> | null => {
  if (!settings.enabled) return null;
  const errors = proxySettingsErrors(settings, telegramLib);
  const valid = (slot: "default" | ProxyService) =>
    Object.keys(errors[slot]).length === 0;
  const block: Record<string, unknown> = {};
  // The Pyrofork/https conflict is shown on the default slot, but it only
  // concerns Telegram: Discord, GitHub and GitLab still get the default, and
  // Telegram is opted out of it (the form still shows the error).
  const telegramConflict = telegramInheritsUnsupportedDefault(settings, telegramLib);
  const hasDefault =
    settings.default.mode === "custom" &&
    Object.keys(proxyEntryErrors(settings.default, "default", telegramLib)).length === 0;
  if (hasDefault) block.default = proxyEntryToYaml(settings.default);
  PROXY_SERVICES.forEach((service) => {
    const entry = settings[service];
    if (entry.mode === "custom") {
      if (valid(service)) block[service] = proxyEntryToYaml(entry);
    } else if (
      hasDefault &&
      (entry.mode === "direct" || (service === "telegram" && telegramConflict))
    ) {
      // Only needed to opt out of the default; Telegram is also opted out
      // when it cannot use the default (see telegramConflict).
      block[service] = "none";
    }
  });
  return Object.keys(block).length > 0 ? block : null;
};

// -- import -------------------------------------------------------------------

type Mapping = Record<string, unknown>;

const isMapping = (value: unknown): value is Mapping =>
  typeof value === "object" && value !== null && !Array.isArray(value);

// YAML gives numbers for unquoted digits (``password: 123456``); the server
// accepts them through str(), so the form keeps them as text.
const asString = (value: unknown): string =>
  typeof value === "string"
    ? value
    : typeof value === "number" || typeof value === "bigint"
      ? String(value)
      : "";

const MAPPING_KEYS = [
  "url",
  "password",
  "password_env",
  "password_file",
  "secret",
  "secret_env",
  "secret_file",
  "ca_file",
  "verify",
];

// One entry of the block back into the form; ``note`` reports what the
// form cannot represent.
export const proxyEntryFromYaml = (
  raw: unknown,
  path: string,
  note: (line: string) => void
): ProxyEntry => {
  const entry = newProxyEntry("custom");
  let url = "";
  if (isMapping(raw)) {
    Object.keys(raw)
      .filter((key) => !MAPPING_KEYS.includes(key))
      .forEach((key) => note(`${path}.${key} is not part of this form and was left out`));
    url = asString(raw.url).trim();
    if (asString(raw.password) !== "") {
      entry.password_source = "inline";
      entry.password = asString(raw.password);
    } else if (asString(raw.password_env) !== "") {
      entry.password_source = "env";
      entry.password_env = asString(raw.password_env);
    } else if (asString(raw.password_file) !== "") {
      entry.password_source = "file";
      entry.password_file = asString(raw.password_file);
    }
    if (asString(raw.secret) !== "") {
      entry.secret_source = "inline";
      entry.secret = asString(raw.secret);
    } else if (asString(raw.secret_env) !== "") {
      entry.secret_source = "env";
      entry.secret_env = asString(raw.secret_env);
    } else if (asString(raw.secret_file) !== "") {
      entry.secret_source = "file";
      entry.secret_file = asString(raw.secret_file);
    }
    entry.ca_file = asString(raw.ca_file);
    // YAML usually gives a boolean here; a string form is accepted too.
    entry.verify =
      raw.verify === false
        ? false
        : !["false", "no", "off"].includes(asString(raw.verify).trim().toLowerCase());
  } else {
    url = asString(raw).trim();
  }

  if (["", "none", "direct"].includes(url.toLowerCase())) {
    return { ...newProxyEntry("direct") };
  }

  const link = parseMTProxyLink(url);
  if (link) {
    entry.scheme = "mtproto";
    entry.host = link.host;
    entry.port = link.port;
    if (entry.secret_source === "inline" && entry.secret === "") {
      entry.secret = link.secret;
    }
    return entry;
  }

  const match = url.match(/^([a-z0-9]+):\/\/(?:([^@/]*)@)?(\[[^\]]+\]|[^:/?]+):(\d+)\/?(?:\?(.*))?$/i);
  if (!match) {
    note(`${path}: '${url}' could not be read, the form leaves it out`);
    return newProxyEntry("default");
  }
  const scheme = match[1].toLowerCase() as ProxyScheme;
  if (!PROXY_SCHEMES.includes(scheme)) {
    note(`${path}: unknown proxy scheme '${scheme}', the form leaves it out`);
    return newProxyEntry("default");
  }
  entry.scheme = scheme;
  entry.host = match[3].replace(/^\[|\]$/g, "");
  entry.port = match[4];
  if (match[2]) {
    const [user, ...rest] = match[2].split(":");
    entry.username = decodeURIComponent(user);
    if (rest.length > 0) {
      entry.password_source = "inline";
      entry.password = decodeURIComponent(rest.join(":"));
    }
  }
  if (scheme === "mtproto" && match[5]) {
    const secret = queryParam(match[5], "secret");
    if (secret && entry.secret_source === "inline" && entry.secret === "") {
      entry.secret = secret;
    }
  }
  return entry;
};

export const proxySettingsFromYaml = (
  raw: unknown,
  note: (line: string) => void
): ProxySettings => {
  const settings = defaultProxySettings();
  if (!isMapping(raw)) return settings;
  settings.enabled = true;
  Object.keys(raw)
    .filter((key) => key !== "default" && !PROXY_SERVICES.includes(key as ProxyService))
    .forEach((key) => note(`proxy.${key} is not part of this form and was left out`));
  if ("default" in raw) {
    const entry = proxyEntryFromYaml(raw.default, "proxy.default", note);
    settings.default = entry.mode === "custom" ? entry : newProxyEntry("direct");
  }
  PROXY_SERVICES.forEach((service) => {
    if (service in raw) {
      settings[service] = proxyEntryFromYaml(raw[service], `proxy.${service}`, note);
    }
  });
  return settings;
};
