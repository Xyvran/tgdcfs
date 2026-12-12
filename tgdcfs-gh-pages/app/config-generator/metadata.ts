// The ``metadata`` block of a file system: form state, YAML output,
// import and validation.
//
// Mirrors MetadataConfig in tgdcfs/config.py. The short form names one
// backend (type plus its settings); the long form names several
// (``backends``) and replicates the tree between them, optionally with
// one group of backends per subtree (``routes``).

export type MetadataType = "pinned_message" | "github_repo" | "gitlab_repo";
export type Redundancy = "single" | "mirror" | "triple";

export const METADATA_TYPES: readonly MetadataType[] = [
  "pinned_message",
  "github_repo",
  "gitlab_repo",
];
export const REDUNDANCY_LEVELS: Record<Redundancy, number> = {
  single: 1,
  mirror: 2,
  triple: 3,
};

export const METADATA_TYPE_LABELS: Record<MetadataType, string> = {
  pinned_message: "Pinned Message",
  github_repo: "GitHub Repository",
  gitlab_repo: "GitLab Repository",
};

export const GITLAB_COM = "https://gitlab.com";
export const DEFAULT_FLUSH_INTERVAL = 5;

export interface GithubRepoForm {
  repo: string;
  commit: string;
  access_token: string;
}

export interface GitlabRepoForm {
  url: string;
  project: string;
  branch: string;
  access_token: string;
  // "" checks the certificate, "false" does not, anything else is the
  // path of a CA bundle.
  ssl_verify: string;
}

export interface MetadataBackendForm {
  name: string;
  type: MetadataType;
  github_repo: GithubRepoForm;
  gitlab_repo: GitlabRepoForm;
}

export interface MetadataRouteForm {
  path: string;
  // The first one is the route's writer.
  backends: string[];
}

export interface MetadataForm {
  // Short form: one backend.
  type: MetadataType;
  github_repo: GithubRepoForm;
  gitlab_repo: GitlabRepoForm;
  // Long form: several backends.
  replicated: boolean;
  backends: MetadataBackendForm[];
  redundancy: Redundancy;
  writer: string;
  use_routes: boolean;
  routes: MetadataRouteForm[];
  flush_interval_seconds: number;
  auto_promote: boolean;
}

export const newGithubRepo = (): GithubRepoForm => ({
  repo: "",
  commit: "master",
  access_token: "",
});

export const newGitlabRepo = (): GitlabRepoForm => ({
  url: GITLAB_COM,
  project: "",
  branch: "main",
  access_token: "",
  ssl_verify: "",
});

export const newMetadataBackend = (
  name: string,
  type: MetadataType
): MetadataBackendForm => ({
  name,
  type,
  github_repo: newGithubRepo(),
  gitlab_repo: newGitlabRepo(),
});

export const defaultMetadata = (): MetadataForm => ({
  type: "pinned_message",
  github_repo: newGithubRepo(),
  gitlab_repo: newGitlabRepo(),
  replicated: false,
  backends: [],
  redundancy: "mirror",
  writer: "",
  use_routes: false,
  routes: [{ path: "/", backends: [] }],
  flush_interval_seconds: DEFAULT_FLUSH_INTERVAL,
  auto_promote: true,
});

// Turning replication on starts from the backend chosen so far, so its
// settings are not typed twice.
export const startReplication = (meta: MetadataForm): MetadataForm => {
  const first = newMetadataBackend(
    meta.type === "pinned_message" ? "pinned" : meta.type === "github_repo" ? "github" : "gitlab",
    meta.type
  );
  first.github_repo = { ...meta.github_repo };
  first.gitlab_repo = { ...meta.gitlab_repo };
  return {
    ...meta,
    replicated: true,
    backends: meta.backends.length > 0 ? meta.backends : [first],
    writer: meta.writer || first.name,
  };
};

// -- YAML ---------------------------------------------------------------

const githubToYaml = (repo: GithubRepoForm) => ({
  repo: repo.repo,
  commit: repo.commit,
  access_token: repo.access_token,
});

const gitlabToYaml = (repo: GitlabRepoForm) => {
  const url = repo.url.trim().replace(/\/+$/, "");
  const verify = repo.ssl_verify.trim();
  return {
    ...(url && url !== GITLAB_COM ? { url } : {}),
    project: repo.project,
    branch: repo.branch,
    access_token: repo.access_token,
    ...(verify === "false" ? { ssl_verify: false } : verify ? { ssl_verify: verify } : {}),
  };
};

const backendToYaml = (backend: {
  type: MetadataType;
  github_repo: GithubRepoForm;
  gitlab_repo: GitlabRepoForm;
}) => ({
  type: backend.type,
  ...(backend.type === "github_repo"
    ? { github_repo: githubToYaml(backend.github_repo) }
    : {}),
  ...(backend.type === "gitlab_repo"
    ? { gitlab_repo: gitlabToYaml(backend.gitlab_repo) }
    : {}),
});

export const metadataToYaml = (meta: MetadataForm): Record<string, unknown> => {
  if (!meta.replicated) return backendToYaml(meta);
  const backends: Record<string, unknown> = {};
  meta.backends
    .filter((b) => b.name.trim() !== "")
    .forEach((b) => {
      backends[b.name.trim()] = backendToYaml(b);
    });
  const routes: Record<string, string[]> = {};
  if (meta.use_routes) {
    meta.routes
      .filter((r) => r.path.trim() !== "")
      .forEach((r) => {
        routes[normalizeRoutePath(r.path)] = r.backends;
      });
  }
  return {
    backends,
    ...(meta.redundancy !== "single" ? { redundancy: meta.redundancy } : {}),
    ...(!meta.use_routes && meta.writer ? { writer: meta.writer } : {}),
    ...(meta.use_routes ? { routes } : {}),
    ...(meta.flush_interval_seconds !== DEFAULT_FLUSH_INTERVAL
      ? { flush_interval_seconds: meta.flush_interval_seconds }
      : {}),
    ...(!meta.auto_promote ? { auto_promote: false } : {}),
  };
};

export const normalizeRoutePath = (path: string): string => {
  const parts = path.trim().split("/").filter((p) => p !== "");
  return "/" + parts.join("/");
};

// Whether the file system keeps its tree in a pinned message somewhere.
export const usesPinnedMessage = (meta: MetadataForm): boolean =>
  meta.replicated
    ? meta.backends.some((b) => b.type === "pinned_message")
    : meta.type === "pinned_message";

// -- validation -----------------------------------------------------------

export const metadataErrors = (meta: MetadataForm): string[] => {
  if (!meta.replicated) return [];
  const errors: string[] = [];
  const names = meta.backends.map((b) => b.name.trim());
  if (names.length === 0) errors.push("Add at least one metadata backend");
  if (names.some((n) => n === "")) errors.push("Every backend needs a name");
  if (new Set(names).size !== names.length)
    errors.push("Backend names must be unique");
  if (meta.backends.filter((b) => b.type === "pinned_message").length > 1)
    errors.push("Only one pinned message backend fits a file system");

  const minimum = REDUNDANCY_LEVELS[meta.redundancy];
  if (!meta.use_routes) {
    if (meta.backends.length < minimum)
      errors.push(`Redundancy '${meta.redundancy}' needs at least ${minimum} backends`);
    if (meta.writer && !names.includes(meta.writer))
      errors.push(`The writer '${meta.writer}' is not a backend`);
    return errors;
  }

  const paths = meta.routes.map((r) => normalizeRoutePath(r.path));
  if (!paths.includes("/")) errors.push("A route for '/' is required");
  if (new Set(paths).size !== paths.length)
    errors.push("A route path is listed twice");
  const used = new Map<string, string>();
  meta.routes.forEach((route) => {
    const path = normalizeRoutePath(route.path);
    if (route.path.split("/").some((p) => p === "." || p === ".."))
      errors.push(`Route '${route.path}' is not a clean path`);
    if (route.backends.length < minimum)
      errors.push(
        `Route '${path}' needs at least ${minimum} backends for redundancy '${meta.redundancy}'`
      );
    route.backends.forEach((name) => {
      if (!names.includes(name))
        errors.push(`Route '${path}' names the unknown backend '${name}'`);
      const other = used.get(name);
      if (other !== undefined && other !== path)
        errors.push(`Backend '${name}' is used by '${other}' and '${path}'`);
      used.set(name, path);
    });
  });
  const unused = names.filter((n) => n !== "" && !used.has(n));
  if (unused.length > 0)
    errors.push(`Not used by any route: ${unused.join(", ")}`);
  return errors;
};

// -- import -----------------------------------------------------------------

type Mapping = Record<string, unknown>;

export interface MetadataImportHelpers {
  asMapping: (value: unknown) => Mapping;
  asString: (value: unknown, fallback?: string) => string;
  asBoolean: (value: unknown, fallback: boolean) => boolean;
  asList: (value: unknown) => string[];
  unknownKeys: (path: string, data: Mapping, known: string[]) => void;
  choice: <T extends string>(
    path: string,
    value: unknown,
    allowed: readonly T[],
    fallback: T
  ) => T;
  add: (note: string) => void;
}

const readGithub = (h: MetadataImportHelpers, raw: unknown): GithubRepoForm => {
  const data = h.asMapping(raw);
  return {
    repo: h.asString(data.repo),
    commit: h.asString(data.commit, "master"),
    access_token: h.asString(data.access_token),
  };
};

const readGitlab = (h: MetadataImportHelpers, raw: unknown): GitlabRepoForm => {
  const data = h.asMapping(raw);
  const verify = data.ssl_verify;
  const text = h.asString(verify).trim();
  return {
    url: h.asString(data.url, GITLAB_COM) || GITLAB_COM,
    project: h.asString(data.project),
    branch: h.asString(data.branch, "main"),
    access_token: h.asString(data.access_token),
    ssl_verify:
      verify === undefined || verify === null || ["true", "yes", "on"].includes(text.toLowerCase())
        ? ""
        : ["false", "no", "off"].includes(text.toLowerCase())
          ? "false"
          : text,
  };
};

export const readMetadataYaml = (
  h: MetadataImportHelpers,
  path: string,
  raw: unknown
): MetadataForm => {
  const data = h.asMapping(raw);
  const meta = defaultMetadata();
  if (data.backends === undefined || data.backends === null) {
    h.unknownKeys(path, data, ["name", "type", "github_repo", "gitlab_repo"]);
    meta.type = h.choice(`${path}.type`, data.type, METADATA_TYPES, "pinned_message");
    meta.github_repo = readGithub(h, data.github_repo);
    meta.gitlab_repo = readGitlab(h, data.gitlab_repo);
    return meta;
  }

  h.unknownKeys(path, data, [
    "name",
    "backends",
    "redundancy",
    "writer",
    "routes",
    "flush_interval_seconds",
    "health_interval_seconds",
    "auto_promote",
  ]);
  if (data.health_interval_seconds !== undefined)
    h.add(`${path}.health_interval_seconds has no field in the form and was dropped`);
  meta.replicated = true;
  meta.backends = Object.entries(h.asMapping(data.backends)).map(([name, rawBackend]) => {
    const backend = h.asMapping(rawBackend);
    const where = `${path}.backends.${name}`;
    h.unknownKeys(where, backend, ["type", "github_repo", "gitlab_repo"]);
    return {
      name,
      type: h.choice(`${where}.type`, backend.type, METADATA_TYPES, "pinned_message"),
      github_repo: readGithub(h, backend.github_repo),
      gitlab_repo: readGitlab(h, backend.gitlab_repo),
    };
  });
  meta.redundancy = h.choice(
    `${path}.redundancy`,
    data.redundancy,
    ["single", "mirror", "triple"] as const,
    "single"
  );
  const names = meta.backends.map((b) => b.name);
  meta.writer = h.asString(data.writer) || names[0] || "";
  const routes = h.asMapping(data.routes);
  if (Object.keys(routes).length > 0) {
    meta.use_routes = true;
    meta.routes = Object.entries(routes).map(([routePath, list]) => ({
      path: routePath,
      backends: typeof list === "string" ? [list] : h.asList(list),
    }));
  } else {
    meta.routes = [{ path: "/", backends: [] }];
  }
  const flush = Number(h.asString(data.flush_interval_seconds));
  if (data.flush_interval_seconds !== undefined && Number.isFinite(flush) && flush > 0)
    meta.flush_interval_seconds = flush;
  meta.auto_promote = h.asBoolean(data.auto_promote, true);
  return meta;
};
