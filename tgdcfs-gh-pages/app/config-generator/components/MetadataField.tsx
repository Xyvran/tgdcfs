import { Add, Delete } from "@mui/icons-material";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  Chip,
  FormControl,
  FormControlLabel,
  IconButton,
  InputLabel,
  MenuItem,
  OutlinedInput,
  Select,
  Typography,
} from "@mui/material";
import {
  GithubRepoForm,
  GitlabRepoForm,
  METADATA_TYPES,
  METADATA_TYPE_LABELS,
  MetadataBackendForm,
  MetadataForm,
  MetadataRouteForm,
  MetadataType,
  Redundancy,
  metadataErrors,
  newMetadataBackend,
  startReplication,
} from "../metadata";
import { ConfigTextField } from "./ConfigTextField";

interface MetadataFieldProps {
  metadata: MetadataForm;
  onChange: (metadata: MetadataForm) => void;
}

const TYPE_HELP: Record<MetadataType, string> = {
  pinned_message:
    "The directory tree is kept as a JSON document pinned in the primary store and copied to every mirror. Never delete the pinned file or pin anything else. On a Discord primary the tree has to fit one attachment; use a repository for anything but small trees.",
  github_repo:
    "The directory tree is kept in a GitHub repository, so it survives even the loss of every store.",
  gitlab_repo:
    "The directory tree is kept in a GitLab project, on gitlab.com or a self-hosted instance. Same layout as GitHub, so either can read what the other wrote.",
};

function GithubFields({
  repo,
  onChange,
}: {
  repo: GithubRepoForm;
  onChange: (repo: GithubRepoForm) => void;
}) {
  return (
    <>
      <Box sx={{ display: "flex", alignItems: "flex-start", gap: 1, mb: 1 }}>
        <ConfigTextField
          label="Repository"
          value={repo.repo}
          onChange={(e) => onChange({ ...repo, repo: e.target.value })}
          helperText="Format: username/repository-name"
          required
          style={{ flex: 1 }}
        />
        <ConfigTextField
          label="Commit/Branch"
          value={repo.commit}
          onChange={(e) => onChange({ ...repo, commit: e.target.value })}
          width={200}
        />
      </Box>
      <Box sx={{ display: "flex", alignItems: "flex-start", gap: 1, mb: 2 }}>
        <ConfigTextField
          label="Access Token"
          value={repo.access_token}
          onChange={(e) => onChange({ ...repo, access_token: e.target.value })}
          type="password"
          required
          style={{ flex: 1 }}
        />
        <Button
          variant="outlined"
          component="a"
          size="large"
          href="https://github.com/settings/personal-access-tokens/new"
          target="_blank"
          rel="noopener noreferrer"
          sx={{ textTransform: "none" }}
        >
          Get Token
        </Button>
      </Box>
    </>
  );
}

function GitlabFields({
  repo,
  onChange,
}: {
  repo: GitlabRepoForm;
  onChange: (repo: GitlabRepoForm) => void;
}) {
  return (
    <>
      <Box sx={{ display: "flex", alignItems: "flex-start", gap: 1, mb: 1 }}>
        <ConfigTextField
          label="GitLab URL"
          value={repo.url}
          onChange={(e) => onChange({ ...repo, url: e.target.value })}
          helperText="https://gitlab.com or your own instance"
          style={{ flex: 1 }}
        />
        <ConfigTextField
          label="Project"
          value={repo.project}
          onChange={(e) => onChange({ ...repo, project: e.target.value })}
          helperText="Format: group/project"
          required
          style={{ flex: 1 }}
        />
        <ConfigTextField
          label="Branch"
          value={repo.branch}
          onChange={(e) => onChange({ ...repo, branch: e.target.value })}
          width={160}
        />
      </Box>
      <Box sx={{ display: "flex", alignItems: "flex-start", gap: 1, mb: 2 }}>
        <ConfigTextField
          label="Access Token"
          value={repo.access_token}
          onChange={(e) => onChange({ ...repo, access_token: e.target.value })}
          type="password"
          helperText="Project or personal access token with the api scope"
          required
          style={{ flex: 1 }}
        />
        <ConfigTextField
          label="Certificate check"
          value={repo.ssl_verify}
          onChange={(e) => onChange({ ...repo, ssl_verify: e.target.value })}
          helperText="Empty: on; false: off; or the path of a CA bundle"
          width={260}
        />
      </Box>
    </>
  );
}

function BackendSettings({
  backend,
  onChange,
}: {
  backend: Pick<MetadataBackendForm, "type" | "github_repo" | "gitlab_repo">;
  onChange: (
    patch: Partial<Pick<MetadataBackendForm, "github_repo" | "gitlab_repo">>
  ) => void;
}) {
  if (backend.type === "github_repo")
    return (
      <GithubFields
        repo={backend.github_repo}
        onChange={(github_repo) => onChange({ github_repo })}
      />
    );
  if (backend.type === "gitlab_repo")
    return (
      <GitlabFields
        repo={backend.gitlab_repo}
        onChange={(gitlab_repo) => onChange({ gitlab_repo })}
      />
    );
  return null;
}

function TypeSelect({
  value,
  onChange,
  label = "Metadata Type",
}: {
  value: MetadataType;
  onChange: (type: MetadataType) => void;
  label?: string;
}) {
  return (
    <FormControl size="small" sx={{ minWidth: 200 }}>
      <InputLabel>{label}</InputLabel>
      <Select
        value={value}
        label={label}
        onChange={(e) => onChange(e.target.value as MetadataType)}
      >
        {METADATA_TYPES.map((type) => (
          <MenuItem key={type} value={type}>
            {METADATA_TYPE_LABELS[type]}
          </MenuItem>
        ))}
      </Select>
    </FormControl>
  );
}

function RouteRow({
  route,
  names,
  onChange,
  onDelete,
}: {
  route: MetadataRouteForm;
  names: string[];
  onChange: (route: MetadataRouteForm) => void;
  onDelete?: () => void;
}) {
  return (
    <Box sx={{ display: "flex", alignItems: "flex-start", gap: 1, mb: 1 }}>
      <ConfigTextField
        label="Folder"
        value={route.path}
        onChange={(e) => onChange({ ...route, path: e.target.value })}
        helperText={route.path === "/" ? "Everything not routed elsewhere" : "e.g. /Privat"}
        width={200}
        disabled={route.path === "/" && !onDelete}
      />
      <FormControl size="small" sx={{ minWidth: 300, flex: 1 }}>
        <InputLabel>Backends (first one writes)</InputLabel>
        <Select
          multiple
          value={route.backends}
          onChange={(e) => {
            const value = e.target.value;
            onChange({
              ...route,
              backends: typeof value === "string" ? value.split(",") : value,
            });
          }}
          input={<OutlinedInput label="Backends (first one writes)" />}
          renderValue={(selected) => (
            <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.5 }}>
              {selected.map((name, i) => (
                <Chip
                  key={name}
                  label={i === 0 ? `${name} (writer)` : name}
                  size="small"
                  color={i === 0 ? "primary" : "default"}
                />
              ))}
            </Box>
          )}
        >
          {names.map((name) => (
            <MenuItem key={name} value={name}>
              {name}
            </MenuItem>
          ))}
        </Select>
      </FormControl>
      {onDelete && (
        <IconButton color="error" onClick={onDelete} size="small" sx={{ mt: 0.5 }}>
          <Delete />
        </IconButton>
      )}
    </Box>
  );
}

export function MetadataField({ metadata, onChange }: MetadataFieldProps) {
  const update = (patch: Partial<MetadataForm>) =>
    onChange({ ...metadata, ...patch });
  const errors = metadataErrors(metadata);
  const names = metadata.backends
    .map((b) => b.name.trim())
    .filter((n) => n !== "");

  const updateBackend = (index: number, patch: Partial<MetadataBackendForm>) => {
    const backends = [...metadata.backends];
    const before = backends[index];
    backends[index] = { ...before, ...patch };
    const renamed =
      patch.name !== undefined && patch.name.trim() !== before.name.trim();
    const rename = (n: string) => (n === before.name.trim() ? patch.name!.trim() : n);
    update({
      backends,
      ...(renamed
        ? {
            writer: rename(metadata.writer),
            routes: metadata.routes.map((r) => ({
              ...r,
              backends: r.backends.map(rename),
            })),
          }
        : {}),
    });
  };

  const removeBackend = (index: number) => {
    const name = metadata.backends[index].name.trim();
    const backends = metadata.backends.filter((_, i) => i !== index);
    update({
      backends,
      writer:
        metadata.writer === name ? backends[0]?.name.trim() || "" : metadata.writer,
      routes: metadata.routes.map((r) => ({
        ...r,
        backends: r.backends.filter((n) => n !== name),
      })),
    });
  };

  const addBackend = () => {
    const taken = new Set(names);
    let i = metadata.backends.length + 1;
    while (taken.has(`backend${i}`)) i += 1;
    update({
      backends: [
        ...metadata.backends,
        newMetadataBackend(`backend${i}`, "github_repo"),
      ],
    });
  };

  return (
    <Box sx={{ mb: 2 }}>
      <Typography variant="subtitle2" sx={{ mb: 1 }}>
        Metadata
      </Typography>
      <FormControlLabel
        sx={{ mb: 1 }}
        control={
          <Checkbox
            checked={metadata.replicated}
            onChange={(e) =>
              onChange(
                e.target.checked
                  ? startReplication(metadata)
                  : { ...metadata, replicated: false }
              )
            }
          />
        }
        label="Keep the directory tree in several backends (mirror, triple mirror or per folder)"
      />

      {!metadata.replicated && (
        <>
          <Box sx={{ mb: 1 }}>
            <TypeSelect
              value={metadata.type}
              onChange={(type) => update({ type })}
            />
          </Box>
          <Typography variant="body2" color="text.secondary" sx={{ mb: 2, pl: 2 }}>
            {TYPE_HELP[metadata.type]}
          </Typography>
          <BackendSettings
            backend={metadata}
            onChange={(patch) => update(patch)}
          />
        </>
      )}

      {metadata.replicated && (
        <>
          <Typography variant="body2" color="text.secondary" sx={{ mb: 2, pl: 2 }}>
            One backend is the writer; the others receive a copy of the tree a
            few seconds after each change, stamped with a generation number. At
            start the tree is read from the fastest backend that holds the newest
            generation. If the writer fails, the most current replica takes over.
          </Typography>

          {metadata.backends.map((backend, index) => (
            <Box
              key={index}
              sx={{ pl: 2, mb: 2, borderLeft: 2, borderColor: "divider" }}
            >
              <Box sx={{ display: "flex", alignItems: "flex-start", gap: 1, mb: 1 }}>
                <ConfigTextField
                  label="Backend name"
                  value={backend.name}
                  onChange={(e) => updateBackend(index, { name: e.target.value })}
                  width={180}
                  required
                />
                <TypeSelect
                  label="Type"
                  value={backend.type}
                  onChange={(type) => updateBackend(index, { type })}
                />
                <IconButton
                  color="error"
                  onClick={() => removeBackend(index)}
                  size="small"
                  sx={{ mt: 0.5 }}
                >
                  <Delete />
                </IconButton>
              </Box>
              <BackendSettings
                backend={backend}
                onChange={(patch) => updateBackend(index, patch)}
              />
            </Box>
          ))}
          <Button
            startIcon={<Add />}
            onClick={addBackend}
            size="small"
            sx={{ mb: 2, textTransform: "none" }}
          >
            Add metadata backend
          </Button>

          <Box sx={{ display: "flex", alignItems: "flex-start", gap: 1, mb: 1, flexWrap: "wrap" }}>
            <FormControl size="small" sx={{ minWidth: 220 }}>
              <InputLabel>Redundancy</InputLabel>
              <Select
                value={metadata.redundancy}
                label="Redundancy"
                onChange={(e) =>
                  update({ redundancy: e.target.value as Redundancy })
                }
              >
                <MenuItem value="single">Single (at least 1)</MenuItem>
                <MenuItem value="mirror">Mirror (at least 2)</MenuItem>
                <MenuItem value="triple">Triple mirror (at least 3)</MenuItem>
              </Select>
            </FormControl>
            {!metadata.use_routes && (
              <FormControl size="small" sx={{ minWidth: 200 }}>
                <InputLabel>Writer</InputLabel>
                <Select
                  value={names.includes(metadata.writer) ? metadata.writer : ""}
                  label="Writer"
                  onChange={(e) => update({ writer: e.target.value })}
                >
                  {names.map((name) => (
                    <MenuItem key={name} value={name}>
                      {name}
                    </MenuItem>
                  ))}
                </Select>
              </FormControl>
            )}
            <ConfigTextField
              label="Replication delay (seconds)"
              type="number"
              value={metadata.flush_interval_seconds}
              onChange={(e) => {
                const value = Number(e.target.value);
                if (Number.isFinite(value) && value > 0)
                  update({ flush_interval_seconds: value });
              }}
              helperText="Changes are bundled for this long"
              width={220}
            />
          </Box>
          <FormControlLabel
            control={
              <Checkbox
                checked={metadata.auto_promote}
                onChange={(e) => update({ auto_promote: e.target.checked })}
              />
            }
            label="A replica takes over when the writer fails"
          />
          <FormControlLabel
            control={
              <Checkbox
                checked={metadata.use_routes}
                onChange={(e) =>
                  update({
                    use_routes: e.target.checked,
                    routes:
                      e.target.checked &&
                      metadata.routes.every((r) => r.backends.length === 0)
                        ? [
                            {
                              path: "/",
                              backends: [
                                ...(names.includes(metadata.writer) ? [metadata.writer] : []),
                                ...names.filter((n) => n !== metadata.writer),
                              ],
                            },
                          ]
                        : metadata.routes,
                  })
                }
              />
            }
            label="Different backends per folder"
          />

          {metadata.use_routes && (
            <Box sx={{ pl: 2, mt: 1 }}>
              <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
                Every folder listed here is held by its own backends; the
                longest matching folder wins. A backend belongs to one folder
                only. Route folders cannot be moved or deleted over WebDAV.
              </Typography>
              {metadata.routes.map((route, index) => (
                <RouteRow
                  key={index}
                  route={route}
                  names={names}
                  onChange={(changed) => {
                    const routes = [...metadata.routes];
                    routes[index] = changed;
                    update({ routes });
                  }}
                  onDelete={
                    route.path === "/" && index === 0
                      ? undefined
                      : () =>
                          update({
                            routes: metadata.routes.filter((_, i) => i !== index),
                          })
                  }
                />
              ))}
              <Button
                startIcon={<Add />}
                onClick={() =>
                  update({
                    routes: [...metadata.routes, { path: "", backends: [] }],
                  })
                }
                size="small"
                sx={{ textTransform: "none" }}
              >
                Add folder route
              </Button>
            </Box>
          )}

          {errors.length > 0 && (
            <Alert severity="error" sx={{ mt: 1 }}>
              {errors.map((error) => (
                <div key={error}>{error}</div>
              ))}
            </Alert>
          )}
        </>
      )}
    </Box>
  );
}
