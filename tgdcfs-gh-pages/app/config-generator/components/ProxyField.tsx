import {
  Alert,
  Box,
  Checkbox,
  FormControl,
  FormControlLabel,
  FormHelperText,
  InputLabel,
  MenuItem,
  Select,
  Typography,
} from "@mui/material";
import { useId, useState } from "react";
import {
  CredentialSource,
  PROXY_SCHEMES,
  PROXY_SERVICES,
  ProxyEntry,
  ProxyErrors,
  ProxyMode,
  ProxyScheme,
  ProxyService,
  ProxySettings,
  parseMTProxyLink,
  proxySettingsErrors,
} from "../proxy";
import { ConfigTextField } from "./ConfigTextField";
import { FieldRow } from "./FieldRow";
import { PasswordField } from "./PasswordField";

type Slot = "default" | ProxyService;

const SLOT_LABELS: Record<Slot, string> = {
  default: "Default (every service without its own setting)",
  telegram: "Telegram",
  discord: "Discord",
  github: "GitHub (metadata)",
  gitlab: "GitLab (metadata)",
};

const SCHEME_LABELS: Record<ProxyScheme, string> = {
  socks5h: "SOCKS5, names resolved by the proxy (socks5h)",
  socks5: "SOCKS5 (socks5)",
  socks4: "SOCKS4 (socks4)",
  http: "HTTP CONNECT (http)",
  https: "HTTP CONNECT over TLS (https)",
  mtproto: "MTProxy (mtproto)",
};

const SOURCE_LABELS: Record<CredentialSource, string> = {
  inline: "In the config",
  env: "Environment variable",
  file: "File",
};

interface ProxyFieldProps {
  settings: ProxySettings;
  telegramLib: "pyrogram" | "telethon";
  onChange: (settings: ProxySettings) => void;
}

export function ProxyField({ settings, telegramLib, onChange }: ProxyFieldProps) {
  const errors = proxySettingsErrors(settings, telegramLib);
  const update = (slot: Slot, entry: ProxyEntry) =>
    onChange({ ...settings, [slot]: entry });

  return (
    <Box>
      <FormControlLabel
        label="Route outbound traffic through a proxy"
        control={
          <Checkbox
            checked={settings.enabled}
            onChange={(e) => onChange({ ...settings, enabled: e.target.checked })}
          />
        }
      />
      {settings.enabled && (
        <Box sx={{ display: "flex", flexDirection: "column", gap: 3, mt: 1 }}>
          {(["default", ...PROXY_SERVICES] as Slot[]).map((slot) => (
            <ProxyEntryField
              key={slot}
              slot={slot}
              entry={settings[slot]}
              errors={errors[slot]}
              telegramLib={telegramLib}
              hasDefault={settings.default.mode === "custom"}
              onChange={(entry) => update(slot, entry)}
            />
          ))}
        </Box>
      )}
    </Box>
  );
}

interface ProxyEntryFieldProps {
  slot: Slot;
  entry: ProxyEntry;
  errors: ProxyErrors;
  telegramLib: "pyrogram" | "telethon";
  hasDefault: boolean;
  onChange: (entry: ProxyEntry) => void;
}

function ProxyEntryField({
  slot,
  entry,
  errors,
  telegramLib,
  hasDefault,
  onChange,
}: ProxyEntryFieldProps) {
  const [link, setLink] = useState("");
  const id = useId();
  const set = <K extends keyof ProxyEntry>(key: K, value: ProxyEntry[K]) =>
    onChange({ ...entry, [key]: value });

  const schemes = PROXY_SCHEMES.filter(
    (s) => s !== "mtproto" || slot === "telegram"
  );
  const modes: { value: ProxyMode; label: string }[] =
    slot === "default"
      ? [
          { value: "direct", label: "No default" },
          { value: "custom", label: "Proxy" },
        ]
      : [
          {
            value: "default",
            label: hasDefault ? "Use the default" : "Direct (no default set)",
          },
          { value: "direct", label: "Direct, even with a default" },
          { value: "custom", label: "Own proxy" },
        ];

  const pasteLink = (value: string) => {
    setLink(value);
    const parsed = parseMTProxyLink(value);
    if (parsed) {
      onChange({
        ...entry,
        scheme: "mtproto",
        host: parsed.host,
        port: parsed.port,
        secret_source: "inline",
        secret: parsed.secret,
      });
    }
  };

  return (
    <Box sx={{ pl: 2, borderLeft: 2, borderColor: "divider" }}>
      <Typography variant="subtitle1" sx={{ fontWeight: 600, mb: 1 }}>
        {SLOT_LABELS[slot]}
      </Typography>
      <FormControl size="small" sx={{ width: 300, mb: 2 }}>
        <InputLabel id={`${id}-mode`}>Connection</InputLabel>
        <Select
          labelId={`${id}-mode`}
          value={entry.mode}
          label="Connection"
          onChange={(e) => set("mode", e.target.value as ProxyMode)}
        >
          {modes.map((m) => (
            <MenuItem key={m.value} value={m.value}>
              {m.label}
            </MenuItem>
          ))}
        </Select>
      </FormControl>

      {entry.mode === "custom" && (
        <Box sx={{ display: "flex", flexDirection: "column", gap: 2 }}>
          <FormControl size="small" sx={{ width: 420 }} error={!!errors.scheme}>
            <InputLabel id={`${id}-type`}>Type</InputLabel>
            <Select
              labelId={`${id}-type`}
              value={entry.scheme}
              label="Type"
              onChange={(e) => {
                const scheme = e.target.value as ProxyScheme;
                // SOCKS4 has no password and hides its field; drop a
                // password from another scheme so it cannot invalidate
                // the entry unseen.
                onChange(
                  scheme === "socks4"
                    ? {
                        ...entry,
                        scheme,
                        password_source: "inline",
                        password: "",
                        password_env: "",
                        password_file: "",
                      }
                    : { ...entry, scheme }
                );
              }}
            >
              {schemes.map((s) => (
                <MenuItem key={s} value={s}>
                  {SCHEME_LABELS[s]}
                </MenuItem>
              ))}
            </Select>
            {errors.scheme && <FormHelperText>{errors.scheme}</FormHelperText>}
          </FormControl>

          {slot === "telegram" &&
            telegramLib === "pyrogram" &&
            entry.scheme !== "https" &&
            entry.scheme !== "mtproto" && (
              <Typography variant="caption" color="text.secondary">
                With Pyrofork only socks4, socks5 and http are available;
                https and MTProxy need Telethon.
              </Typography>
            )}

          {entry.scheme === "mtproto" && (
            <>
              <ConfigTextField
                label="Paste a t.me/proxy or tg://proxy link (optional)"
                value={link}
                onChange={(e) => pasteLink(e.target.value)}
                helperText={
                  link && !parseMTProxyLink(link)
                    ? "Not a complete MTProxy link (server, port and secret)"
                    : "Fills in server, port and secret"
                }
                error={!!link && !parseMTProxyLink(link)}
                width={520}
              />
              <Alert severity="info">
                Plain and &apos;dd&apos; secrets work. Fake-TLS secrets (starting
                with &apos;ee&apos;) are not supported. MTProxy servers are often
                slower than a direct connection.
              </Alert>
            </>
          )}

          <FieldRow>
            <ConfigTextField
              label="Host"
              value={entry.host}
              onChange={(e) => set("host", e.target.value)}
              error={!!errors.host}
              helperText={errors.host}
              required
            />
            <ConfigTextField
              label="Port"
              value={entry.port}
              onChange={(e) => set("port", e.target.value.replace(/\D/g, ""))}
              error={!!errors.port}
              helperText={errors.port}
              required
              width={120}
            />
          </FieldRow>

          {entry.scheme === "mtproto" ? (
            <CredentialFields
              label="Secret"
              source={entry.secret_source}
              inline={entry.secret}
              env={entry.secret_env}
              file={entry.secret_file}
              error={errors.secret}
              onSource={(v) => set("secret_source", v)}
              onInline={(v) => set("secret", v)}
              onEnv={(v) => set("secret_env", v)}
              onFile={(v) => set("secret_file", v)}
            />
          ) : (
            <>
              <ConfigTextField
                label={entry.scheme === "socks4" ? "User id (optional)" : "User name (optional)"}
                value={entry.username}
                onChange={(e) => set("username", e.target.value)}
                error={!!errors.username}
                helperText={errors.username}
              />
              {entry.scheme !== "socks4" && (
                <CredentialFields
                  label="Password (optional)"
                  source={entry.password_source}
                  inline={entry.password}
                  env={entry.password_env}
                  file={entry.password_file}
                  error={errors.password}
                  onSource={(v) => set("password_source", v)}
                  onInline={(v) => set("password", v)}
                  onEnv={(v) => set("password_env", v)}
                  onFile={(v) => set("password_file", v)}
                />
              )}
            </>
          )}

          {entry.scheme === "https" && (
            <>
              <ConfigTextField
                label="CA file for the proxy's certificate (optional)"
                value={entry.ca_file}
                onChange={(e) => set("ca_file", e.target.value)}
                helperText="Only needed for a private CA; must exist on the server"
                width={420}
              />
              <FormControlLabel
                label="Verify the proxy's certificate (turn off for tests only)"
                control={
                  <Checkbox
                    checked={entry.verify}
                    onChange={(e) => set("verify", e.target.checked)}
                  />
                }
              />
            </>
          )}
        </Box>
      )}
    </Box>
  );
}

interface CredentialFieldsProps {
  label: string;
  source: CredentialSource;
  inline: string;
  env: string;
  file: string;
  error?: string;
  onSource: (value: CredentialSource) => void;
  onInline: (value: string) => void;
  onEnv: (value: string) => void;
  onFile: (value: string) => void;
}

function CredentialFields({
  label,
  source,
  inline,
  env,
  file,
  error,
  onSource,
  onInline,
  onEnv,
  onFile,
}: CredentialFieldsProps) {
  const id = useId();
  return (
    <FieldRow>
      <FormControl size="small" sx={{ width: 220 }}>
        <InputLabel id={id}>{`${label.replace(" (optional)", "")} source`}</InputLabel>
        <Select
          labelId={id}
          value={source}
          label={`${label.replace(" (optional)", "")} source`}
          onChange={(e) => onSource(e.target.value as CredentialSource)}
        >
          {(Object.keys(SOURCE_LABELS) as CredentialSource[]).map((s) => (
            <MenuItem key={s} value={s}>
              {SOURCE_LABELS[s]}
            </MenuItem>
          ))}
        </Select>
      </FormControl>
      {source === "inline" && (
        <PasswordField
          label={label}
          value={inline}
          onChange={onInline}
          error={!!error}
          helperText={error}
        />
      )}
      {source === "env" && (
        <ConfigTextField
          label="Environment variable"
          value={env}
          onChange={(e) => onEnv(e.target.value)}
          error={!!error}
          helperText={error ?? "Read by the server at startup"}
        />
      )}
      {source === "file" && (
        <ConfigTextField
          label="File path"
          value={file}
          onChange={(e) => onFile(e.target.value)}
          error={!!error}
          helperText={error ?? "Path on the server"}
        />
      )}
    </FieldRow>
  );
}
