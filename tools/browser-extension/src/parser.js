/**
 * Legacy contrebombarde.com HTML parser.
 *
 * Pure ES module with zero browser-global dependencies (accepts any DOM Document
 * supporting querySelector / querySelectorAll), so it runs identically in the
 * browser extension and in Node.js unit tests.
 *
 * All CSS selectors are centralized in `SELECTORS` below so updating against
 * real legacy HTML changes is straightforward.
 */

export const DEFAULT_BASE_URL = "https://www.contrebombarde.com";

export const SELECTORS = {
  auth: {
    // Explicit logout / sign-out indicators proving an active authenticated session
    logoutLinks: [
      'a[href*="/auth/logout"]',
      'a[href*="logout"]',
      'a[href*="signout"]',
      'a[href*="sign-out"]',
      'a[href*="logoff"]',
      'form[action*="logout"]',
    ],
    // Explicit authenticated user navigation / profile links
    profileLinks: [
      'a[data-current-user-profile]',
      '#my_acc_but a[href*="/concerthall/user/"]',
      '#my_acc_but a[href*="/user/"]',
      '.my_acc_opt a[href*="/concerthall/user/"]',
      '.my_acc_opt a[href*="/user/"]',
      '#header a[href*="/concerthall/user/"]',
      '#header a[href*="/user/"]',
      '#user-nav a[href*="/concerthall/user/"]',
      '#user-menu a[href*="/concerthall/user/"]',
      '.user-menu a[href*="/concerthall/user/"]',
      '.navbar a[href*="/concerthall/user/"]',
      'header a[href*="/concerthall/user/"]',
      'nav a[href*="/concerthall/user/"]',
      'a[href*="/concerthall/myprofile"]',
      'a[href*="/concerthall/profile"]',
      'a[href*="/concerthall/account"]',
      'header a[href*="/user/"]',
      'nav a[href*="/user/"]',
      'a[href*="/myprofile"]',
      'a[href*="/account/profile"]',
    ],
    // Explicit logged-in username containers
    username: [
      '[data-current-user]',
      '#logged-in-user',
      '.logged-in-user',
      '.user-menu .username',
      '#user-nav .username',
      '.navbar-user .username',
      '.account-name',
    ],
    // Login form markers (used only to confirm anonymous state when no logout exists)
    loginForms: [
      'form[action*="login"]',
      'form[action*="signin"]',
      'input[name="password"][type="password"]',
    ],
  },

  profile: {
    bio: [
      '[data-field="bio"]',
      '.profile-bio',
      '#profile-bio',
      '#bio',
      '.member-bio',
      '.user-bio',
    ],
    location: [
      '[data-field="location"]',
      '.profile-location',
      '#profile-location',
      '#location',
      '.member-location',
    ],
    vpoSetup: [
      '[data-field="vpo_setup"]',
      '.profile-vpo-setup',
      '.vpo-setup',
      '#vpo-setup',
      '#vpo_setup',
      '.profile-setup',
      '.member-setup',
    ],
    websiteLink: [
      '[data-field="website"] a[href]',
      '.profile-website a[href]',
      'a.profile-website[href]',
      'a[rel~="me"][href]',
    ],
    youtubeLink: [
      '[data-field="youtube"] a[href]',
      '.profile-youtube a[href]',
      'a[href*="youtube.com/"]',
      'a[href*="youtu.be/"]',
    ],
    sampleSetContainers: [
      '[data-sample-sets]',
      '.owned-sample-sets',
      '#owned-sample-sets',
      '.sample-sets-list',
      '#sample-sets',
      '.member-organs',
      '.user-organs',
    ],
    sampleSetItems: [
      '[data-sample-set]',
      '.owned-sample-sets li',
      '.owned-sample-sets tr',
      '#owned-sample-sets li',
      '.sample-sets-list li',
      '.sample-sets-list tr',
      '#sample-sets li',
      '.member-organs li',
      '.user-organs li',
    ],
    sampleSetName: [
      '[data-sample-set-name]',
      '.sample-set-name',
      '.organ-name',
      'a',
      'strong',
    ],
    sampleSetProducer: [
      '[data-sample-set-producer]',
      '.sample-set-producer',
      '.producer',
      '.vendor',
      '.maker',
    ],
    uploadsLinks: [
      'a[data-uploads-link]',
      '.tertiary_nav a[href*="/uploads"]',
      'a[href*="/concerthall/user/"][href$="/uploads"]',
      'a[href*="/concerthall/music/user/"]',
      'a[href*="/concerthall/uploads"]',
      'a[href*="/concerthall/myuploads"]',
      'a[href*="/concerthall/my-uploads"]',
      'a[href*="/uploads"]',
      'a[href*="/recordings"]',
      '.profile-tabs a[href*="music"]',
      '.user-tabs a[href*="music"]',
    ],
    playlistsLinks: [
      'a[data-playlists-link]',
      '.tertiary_nav a[href*="/playlists"]',
      'a[href*="/concerthall/user/"][href$="/playlists"]',
      'a[href*="/concerthall/user/"][href*="/playlists"]',
      'a[href*="/playlists"]',
    ],
    avatar: [
      '.user_page_photo',
      'img.profile-avatar[src]',
      'img.user-avatar[src]',
      '.avatar img[src]',
    ],
    usernameHeading: [
      '.section_title h1',
      'h1.profile-username',
    ],
  },

  uploads: {
    viewAllLinks: [
      '#view_all_but a[href]',
      '#con_user_uploads a[href*="/uploads/view_all"]',
      'a[href*="/uploads/view_all"]',
    ],
    table: [
      '#con_user_uploads table.view_table',
      'table.view_table',
    ],
    itemContainers: [
      '[data-recording-id]',
      '.recording-item',
      '.upload-item',
      '.music-item',
      '.uploads-table tbody tr',
      '.recordings-table tbody tr',
      'table.music-list tbody tr',
      'table tbody tr',
      '.recording-card',
      'article.recording',
    ],
    recordingLinks: [
      'a[href*="/concerthall/music/"]',
    ],
    itemTitle: [
      '.recording-title',
      '.music-title',
      '.upload-title',
      'h2 a',
      'h3 a',
      'h4 a',
      'a[href*="/concerthall/music/"]',
    ],
    itemDate: [
      'time[datetime]',
      'time',
      '.upload-date',
      '.recording-date',
      '.published-date',
      '.date',
      'td.date',
    ],
    nextPage: [
      'a[rel="next"]',
      '.pagination a.next',
      '.pagination li.next a',
      '.pager a.next',
      '.pager-next a',
      'a.next-page',
      'nav.pagination a',
      '.pagination a',
      '.pager a',
    ],
  },

  recording: {
    detailsContainer: [
      '.side_containers.details',
    ],
    title: [
      '[data-field="title"]',
      '.section_title h1',
      'h1.recording-title',
      'h1.music-title',
      '.recording-header h1',
      'article h1',
      'main h1',
      'h1',
    ],
    composer: [
      '[data-field="composer"]',
      '.recording-composer',
      '.composer-name',
      '.composer',
      'a[href*="/composer/"]',
    ],
    catalogueNumber: [
      '[data-field="catalogue_number"]',
      '.catalogue-number',
      '.catalog-number',
      '.opus',
    ],
    sampleSets: [
      '[data-field="sample_set"]',
      '[data-field="sample_sets"]',
      '.recording-sample-set',
      '.sample-set-name',
      '.organ-used',
      'a[href*="/organs/view_organ/"]',
      'a[href*="/sampleset/"]',
      'a[href*="/organ/"]',
    ],
    vpoSoftware: [
      '[data-field="vpo_software"]',
      '.vpo-software',
      '.software-name',
    ],
    periodGenre: [
      '[data-field="period_genre"]',
      '[data-field="genre"]',
      '.recording-genre',
      '.period-genre',
    ],
    acoustics: [
      '[data-field="acoustics"]',
      '.recording-acoustics',
      '.acoustics',
    ],
    livePerformance: [
      '[data-field="is_live"]',
      '.live-performance-badge',
      '.is-live',
    ],
    registrationNotes: [
      '[data-field="registration_notes"]',
      '.registration-notes',
      '#registration-notes',
      '.registration',
      '#registration',
    ],
    description: [
      '[data-field="description"]',
      '.recording-description',
      '#recording-description',
      '.music-description',
      '.description',
      '#description',
      '.program-notes',
      '.performer-notes',
    ],
    tags: [
      '[data-field="tags"] a',
      '.recording-tags a',
      '.tags a',
      '.tag-list .tag',
      'a[rel="tag"]',
    ],
    scoreLinks: [
      '[data-field="score"] a[href]',
      '.score-link a[href]',
      'a.score-link[href]',
      'a[href*="imslp.org"]',
      'a[href*="cpdl.org"]',
      'a[href*="mutopiaproject.org"]',
      'a[href$=".pdf"]',
    ],
    youtubeLinks: [
      '[data-field="youtube"] a[href]',
      '.youtube-link a[href]',
      'a[href*="youtube.com/watch"]',
      'a[href*="youtu.be/"]',
      'iframe[src*="youtube.com/embed/"]',
      'iframe[src*="youtube-nocookie.com/embed/"]',
    ],
    publishedDate: [
      '[data-field="published_at"]',
      'time[datetime]',
      '.published-date',
      '.upload-date',
      '.recording-date',
      'meta[property="article:published_time"]',
    ],
    audioElements: [
      'audio source[src]',
      'audio[src]',
      '#download_piece[href]',
      '[data-audio-url]',
      '[data-mp3]',
      'a.download-audio[href]',
      'a[download][href*=".mp3"]',
      'a[download][href*=".flac"]',
      'a[download][href*=".wav"]',
      'a[download][href*=".ogg"]',
      'a[download][href*=".m4a"]',
      'a[href*=".mp3"]',
      'a[href*=".flac"]',
      'a[href*=".wav"]',
      'a[href*=".ogg"]',
      'a[href*=".m4a"]',
      'a[href*="/download/audio"]',
      'a[href*="/concerthall/download/"]',
    ],
    midiElements: [
      '[data-midi-url]',
      'a.download-midi[href]',
      'a[href*=".mid"]',
      'a[href*=".midi"]',
      'a[href*="/download/midi"]',
      'a[href*="/midi/"]',
    ],
  },

  playlists: {
    table: [
      '#con_user_playlists table#playlists',
      'table#playlists',
    ],
    playlistLinks: [
      'a[href*="/concerthall/playlist/listen/"]',
      'a[href*="/playlist/listen/"]',
    ],
    detailTitle: [
      '.playlist_name b',
      '.playlist_name strong',
      '.playlist_name h1',
      '.playlist_name',
      '.section_title h1',
      'h1',
    ],
  },
};

const NON_RECORDING_MUSIC_SEGMENTS = new Set([
  "user",
  "users",
  "member",
  "members",
  "upload",
  "uploads",
  "new",
  "add",
  "edit",
  "delete",
  "search",
  "browse",
  "list",
  "page",
  "category",
  "categories",
  "composer",
  "composers",
  "organ",
  "organs",
  "sampleset",
  "samplesets",
  "tag",
  "tags",
  "top",
  "recent",
  "latest",
  "popular",
  "random",
  "feed",
  "rss",
]);

const GENERIC_PROFILE_LINK_TEXT = new Set([
  "profile",
  "my profile",
  "view profile",
  "account",
  "my account",
  "settings",
  "edit profile",
  "dashboard",
  "member",
  "user",
  "view user",
  "my uploads",
  "logout",
  "log out",
  "home",
]);

const BLOCK_TEXT_TAGS = new Set([
  "p",
  "div",
  "li",
  "tr",
  "h1",
  "h2",
  "h3",
  "h4",
  "h5",
  "h6",
  "blockquote",
  "pre",
  "dt",
  "dd",
  "section",
  "article",
]);

const SKIP_TEXT_TAGS = new Set(["script", "style", "noscript", "template"]);

const MONTH_MAP = {
  jan: 1,
  january: 1,
  feb: 2,
  february: 2,
  mar: 3,
  march: 3,
  apr: 4,
  april: 4,
  may: 5,
  jun: 6,
  june: 6,
  jul: 7,
  july: 7,
  aug: 8,
  august: 8,
  sep: 9,
  sept: 9,
  september: 9,
  oct: 10,
  october: 10,
  nov: 11,
  november: 11,
  dec: 12,
  december: 12,
};

/**
 * Clean and collapse whitespace in a string.
 */
export function cleanText(value) {
  if (value === null || value === undefined) return "";
  return String(value).replace(/\u00a0/g, " ").replace(/\s+/g, " ").trim();
}

/**
 * Clean multiline text while preserving paragraph breaks.
 */
function cleanMultilineText(value) {
  if (value === null || value === undefined) return "";
  return String(value)
    .replace(/\u00a0/g, " ")
    .replace(/\r\n?/g, "\n")
    .split("\n")
    .map((line) => line.replace(/[ \t]+/g, " ").trim())
    .join("\n")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

/**
 * Extract text from a DOM element preserving `<br>` and block-level line breaks as `\n`.
 */
function extractMultilineText(el) {
  if (!el) return "";

  const hasRichBreaks = Boolean(
    el.querySelector?.("br, p, li, tr, blockquote, h1, h2, h3, h4, h5, h6")
  );
  if (el.childNodes && el.childNodes.length > 0 && hasRichBreaks) {
    const parts = [];
    const walk = (node) => {
      if (!node) return;
      if (typeof node === "string") {
        parts.push(node.replace(/\s+/g, " "));
        return;
      }
      if (node.nodeType === 3) {
        parts.push(String(node.nodeValue ?? node.textContent ?? "").replace(/\s+/g, " "));
        return;
      }
      if (node.nodeType !== undefined && node.nodeType !== 1 && node.nodeType !== 11) {
        return;
      }
      const tag = (node.tagName || "").toLowerCase();
      if (SKIP_TEXT_TAGS.has(tag)) return;
      if (tag === "br") {
        parts.push("\n");
        return;
      }
      const isBlock = node !== el && BLOCK_TEXT_TAGS.has(tag);
      if (isBlock) parts.push("\n");
      const children = node.childNodes || [];
      for (const child of children) {
        walk(child);
      }
      if (isBlock) parts.push("\n");
    };
    walk(el);
    return cleanMultilineText(parts.join(""));
  }

  if (typeof el.innerHTML === "string" && /<br\s*\/?>/i.test(el.innerHTML)) {
    const withBreaks = el.innerHTML
      .replace(/\r\n?/g, "\n")
      .replace(/<br\s*\/?>\s*/gi, "\n")
      .replace(/<\/(?:p|div|li|tr|blockquote|h[1-6])>/gi, "\n")
      .replace(/<[^>]+>/g, "");
    return cleanMultilineText(withBreaks);
  }

  return cleanMultilineText(el.textContent);
}

/**
 * Check whether an audio URL belongs to CometChat notification sounds
 * (e.g. `/concerthall/cometchat/sounds/beep.mp3`) and must be ignored.
 */
function isIgnoredAudioUrl(url) {
  if (!url) return false;
  return /\/cometchat\//i.test(String(url));
}

/**
 * Extract legacy inline `<script>` variables (`logged_user_id`, `fk_music_id`,
 * `fk_user_id`, `playlist_id`, `base_url`, `site_url`) and `zAudio` audio URL when present.
 */
function extractInlineScriptVars(doc) {
  const vars = {
    logged_user_id: null,
    fk_music_id: null,
    fk_user_id: null,
    playlist_id: null,
    base_url: null,
    site_url: null,
    zaudio_url: null,
  };
  if (!doc || typeof doc.querySelectorAll !== "function") return vars;

  let scripts = [];
  try {
    scripts = Array.from(doc.querySelectorAll("script"));
  } catch {
    return vars;
  }

  for (const script of scripts) {
    const text = script.textContent || "";
    if (!text) continue;

    if (!vars.logged_user_id) {
      const m = text.match(/\b(?:var|let|const)?\s*logged_user_id\s*=\s*['"]?(\d+)['"]?/);
      if (m && Number(m[1]) > 0) vars.logged_user_id = m[1];
    }
    if (!vars.fk_music_id) {
      const m = text.match(/\b(?:var|let|const)?\s*fk_music_id\s*=\s*['"]?(\d+)['"]?/);
      if (m && Number(m[1]) > 0) vars.fk_music_id = m[1];
    }
    if (!vars.fk_user_id) {
      const m = text.match(/\b(?:var|let|const)?\s*fk_user_id\s*=\s*['"]?(\d+)['"]?/);
      if (m && Number(m[1]) > 0) vars.fk_user_id = m[1];
    }
    if (!vars.playlist_id) {
      const m = text.match(/\b(?:var|let|const)?\s*playlist_id\s*=\s*['"]?(\d+)['"]?/);
      if (m && Number(m[1]) > 0) vars.playlist_id = m[1];
    }
    if (!vars.base_url) {
      const m = text.match(/\b(?:var|let|const)?\s*base_url\s*=\s*['"]([^'"]+)['"]/);
      if (m) vars.base_url = cleanText(m[1]);
    }
    if (!vars.site_url) {
      const m = text.match(/\b(?:var|let|const)?\s*site_url\s*=\s*['"]([^'"]+)['"]/);
      if (m) vars.site_url = cleanText(m[1]);
    }
    if (!vars.zaudio_url && /\bzAudio\b/.test(text)) {
      const m = text.match(
        /\burl\s*:\s*['"]([^'"]+\.(?:mp3|flac|wav|ogg|m4a|aac|opus)(?:\?[^'"]*)?)['"]/i
      );
      if (m && !isIgnoredAudioUrl(m[1])) vars.zaudio_url = cleanText(m[1]);
    }
  }

  return vars;
}

/**
 * Unescape a JavaScript string literal body (without surrounding quotes).
 */
function unescapeJsString(raw) {
  return raw.replace(
    /\\(u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|[nrtbfv'"\\])/g,
    (_, seq) => {
      if (seq[0] === "u") return String.fromCharCode(parseInt(seq.slice(1), 16));
      if (seq[0] === "x") return String.fromCharCode(parseInt(seq.slice(1), 16));
      const map = {
        n: "\n",
        r: "\r",
        t: "\t",
        b: "\b",
        f: "\f",
        v: "\v",
        "'": "'",
        '"': '"',
        "\\": "\\",
      };
      return map[seq] ?? seq;
    }
  );
}

/**
 * Read a JS quoted string starting at `text[startIdx]` (`'` or `"`).
 * Returns `{ value, endIdx }` where `endIdx` is the index immediately after the closing quote.
 */
function readJsString(text, startIdx) {
  const quote = text[startIdx];
  let i = startIdx + 1;
  let body = "";
  while (i < text.length) {
    const ch = text[i];
    if (ch === "\\") {
      if (i + 1 < text.length) {
        body += ch + text[i + 1];
        i += 2;
        continue;
      }
      break;
    }
    if (ch === quote) {
      return { value: unescapeJsString(body), endIdx: i + 1 };
    }
    body += ch;
    i += 1;
  }
  return { value: unescapeJsString(body), endIdx: i };
}

/**
 * Parse a flat JS object literal body (without outer `{}`) into key->value string pairs.
 * CSP-safe (no eval / Function).
 */
function parseJsObjectLiteral(body) {
  const fields = {};
  let i = 0;
  const len = body.length;

  const skipWsAndComments = () => {
    while (i < len) {
      if (/\s/.test(body[i])) {
        i += 1;
      } else if (body[i] === "/" && body[i + 1] === "/") {
        i += 2;
        while (i < len && body[i] !== "\n") i += 1;
      } else if (body[i] === "/" && body[i + 1] === "*") {
        i += 2;
        while (i < len && !(body[i] === "*" && body[i + 1] === "/")) i += 1;
        i += 2;
      } else {
        break;
      }
    }
  };

  while (i < len) {
    skipWsAndComments();
    if (i >= len) break;
    if (body[i] === ",") {
      i += 1;
      continue;
    }

    // Parse key
    let key = "";
    if (body[i] === '"' || body[i] === "'") {
      const str = readJsString(body, i);
      key = str.value;
      i = str.endIdx;
    } else {
      const keyStart = i;
      while (i < len && /[\w$-]/.test(body[i])) i += 1;
      key = body.slice(keyStart, i);
    }

    skipWsAndComments();
    if (!key || body[i] !== ":") {
      // Advance past unexpected token to avoid infinite loop
      while (i < len && body[i] !== ",") i += 1;
      continue;
    }
    i += 1; // skip ':'
    skipWsAndComments();

    // Parse value
    let value = "";
    if (i < len && (body[i] === '"' || body[i] === "'")) {
      const str = readJsString(body, i);
      value = str.value;
      i = str.endIdx;
    } else {
      const valStart = i;
      let depth = 0;
      while (i < len) {
        const ch = body[i];
        if (ch === '"' || ch === "'") {
          const str = readJsString(body, i);
          i = str.endIdx;
          continue;
        }
        if (ch === "(" || ch === "[" || ch === "{") {
          depth += 1;
        } else if (ch === ")" || ch === "]" || ch === "}") {
          if (depth === 0) break;
          depth -= 1;
        } else if (ch === "," && depth === 0) {
          break;
        }
        i += 1;
      }
      value = body.slice(valStart, i).trim();
    }

    fields[key] = value;
  }

  return fields;
}

/**
 * Extract the array of track objects from `new zAudio(config, [ { ... }, ... ])` in `<script>` tags.
 * CSP-safe (zero eval).
 */
function extractZAudioTracks(doc) {
  if (!doc || typeof doc.querySelectorAll !== "function") return [];

  let scripts = [];
  try {
    scripts = Array.from(doc.querySelectorAll("script"));
  } catch {
    return [];
  }

  for (const script of scripts) {
    const text = script.textContent || "";
    const callMatch = /\bzAudio\s*\(/.exec(text);
    if (!callMatch) continue;

    let i = callMatch.index + callMatch[0].length;
    let depth = 0;
    let arrayStart = -1;
    let arrayEnd = -1;

    while (i < text.length) {
      const ch = text[i];
      if (ch === '"' || ch === "'") {
        const str = readJsString(text, i);
        i = str.endIdx;
        continue;
      }
      if (ch === "/" && text[i + 1] === "/") {
        i += 2;
        while (i < text.length && text[i] !== "\n") i += 1;
        continue;
      }
      if (ch === "/" && text[i + 1] === "*") {
        i += 2;
        while (i < text.length && !(text[i] === "*" && text[i + 1] === "/")) i += 1;
        i += 2;
        continue;
      }

      if (arrayStart === -1) {
        if (ch === "[" && depth === 0) {
          arrayStart = i + 1;
          depth = 1;
        } else if (ch === "(" || ch === "{" || ch === "[") {
          depth += 1;
        } else if (ch === ")" || ch === "}" || ch === "]") {
          if (depth === 0) break; // end of zAudio(...) without array
          depth -= 1;
        }
      } else {
        if (ch === "[" || ch === "{" || ch === "(") {
          depth += 1;
        } else if (ch === "]" || ch === "}" || ch === ")") {
          depth -= 1;
          if (depth === 0 && ch === "]") {
            arrayEnd = i;
            break;
          }
        }
      }
      i += 1;
    }

    if (arrayStart === -1 || arrayEnd === -1) continue;

    const arrayBody = text.slice(arrayStart, arrayEnd);
    const objects = [];
    let j = 0;
    let objDepth = 0;
    let objStart = -1;

    while (j < arrayBody.length) {
      const ch = arrayBody[j];
      if (ch === '"' || ch === "'") {
        const str = readJsString(arrayBody, j);
        j = str.endIdx;
        continue;
      }
      if (ch === "/" && arrayBody[j + 1] === "/") {
        j += 2;
        while (j < arrayBody.length && arrayBody[j] !== "\n") j += 1;
        continue;
      }
      if (ch === "/" && arrayBody[j + 1] === "*") {
        j += 2;
        while (j < arrayBody.length && !(arrayBody[j] === "*" && arrayBody[j + 1] === "/")) j += 1;
        j += 2;
        continue;
      }

      if (ch === "{") {
        if (objDepth === 0) objStart = j + 1;
        objDepth += 1;
      } else if (ch === "}") {
        objDepth -= 1;
        if (objDepth === 0 && objStart !== -1) {
          const objText = arrayBody.slice(objStart, j);
          objects.push(parseJsObjectLiteral(objText));
          objStart = -1;
        }
      }
      j += 1;
    }

    if (objects.length > 0) {
      return objects;
    }
  }

  return [];
}

/**
 * Resolve a relative asset path (like `uploads_images/thumbnails/...`) using `<base>`,
 * `site_url`, `base_url`, or `/concerthall/` root when appropriate.
 */
function resolveAssetUrl(rawPath, doc, baseUrl, scriptVars) {
  const cleaned = cleanText(rawPath);
  if (!cleaned) return null;
  if (/^https?:\/\//i.test(cleaned) || cleaned.startsWith("/") || cleaned.startsWith("//")) {
    return resolveUrl(cleaned, baseUrl);
  }
  const baseTagHref = doc?.querySelector?.("base[href]")?.getAttribute?.("href");
  const rootCandidate = baseTagHref || scriptVars?.site_url || scriptVars?.base_url || null;
  if (rootCandidate) {
    const normalizedRoot = rootCandidate.endsWith("/") ? rootCandidate : `${rootCandidate}/`;
    const resolved = resolveUrl(cleaned, normalizedRoot);
    if (resolved) return resolved;
  }
  // CodeIgniter legacy assets like `uploads_images/...` live under `/concerthall/`
  if (/^uploads_images\//i.test(cleaned)) {
    try {
      const parsedBase = new URL(baseUrl || DEFAULT_BASE_URL);
      if (/\/concerthall(?:\/|$)/i.test(parsedBase.pathname)) {
        return resolveUrl(cleaned, `${parsedBase.origin}/concerthall/`);
      }
    } catch {
      // Fall through to standard resolveUrl
    }
  }
  return resolveUrl(cleaned, baseUrl);
}

/**
 * Split VPO software strings like "Hauptwerk VIII" or "GrandOrgue 3.14" into
 * `{ name, version }`.
 */
function splitSoftwareNameAndVersion(rawSoftware) {
  const cleaned = cleanText(rawSoftware);
  if (!cleaned) return { name: "", version: "" };

  // Roman numeral version suffix (e.g. "Hauptwerk VIII", "Hauptwerk IV")
  const romanMatch = cleaned.match(
    /^(.+?)\s+(I|II|III|IV|V|VI|VII|VIII|IX|X|XI|XII|XIII|XIV|XV|XVI|XVII|XVIII|XIX|XX)$/
  );
  if (romanMatch) {
    return {
      name: cleanText(romanMatch[1]),
      version: romanMatch[2],
    };
  }

  // Numeric/semver version suffix (e.g. "GrandOrgue 3.14", "Hauptwerk v8.2")
  const numMatch = cleaned.match(
    /^(.+?)\s+(?:v\.?|version\s+)?(\d+(?:\.\d+)*(?:[a-z0-9._-]*)?)$/i
  );
  if (numMatch) {
    return {
      name: cleanText(numMatch[1]),
      version: numMatch[2],
    };
  }

  return { name: cleaned, version: "" };
}

/**
 * Normalize acoustics / recording channel labels to Contrebombarde Next codes:
 * "dry", "semi_dry", "wet", "surround", or "".
 */
function normalizeAcoustics(raw) {
  const val = cleanText(raw).toLowerCase();
  if (!val) return "";
  if (
    val.includes("surround") ||
    val.includes("4-channel") ||
    val.includes("multi-channel") ||
    val.includes("multichannel")
  ) {
    return "surround";
  }
  if (
    val.includes("semi-dry") ||
    val.includes("semi dry") ||
    val.includes("semidry") ||
    val.includes("semi_dry")
  ) {
    return "semi_dry";
  }
  if (val.includes("dry")) {
    return "dry";
  }
  if (val.includes("wet") || val.includes("natural reverb")) {
    return "wet";
  }
  return "";
}

/**
 * Resolve a relative or protocol-relative URL safely against baseUrl.
 */
export function resolveUrl(href, baseUrl = DEFAULT_BASE_URL) {
  const raw = cleanText(href);
  if (!raw || raw.startsWith("#") || /^javascript:/i.test(raw) || /^mailto:/i.test(raw)) {
    return null;
  }
  try {
    const resolved = new URL(raw, baseUrl || DEFAULT_BASE_URL);
    if (resolved.protocol !== "http:" && resolved.protocol !== "https:") {
      return null;
    }
    return resolved.href;
  } catch {
    return null;
  }
}

/**
 * Query the first matching element across an ordered list of selectors.
 */
function queryFirst(root, selectors) {
  if (!root || !Array.isArray(selectors)) return null;
  for (const selector of selectors) {
    try {
      const el = root.querySelector(selector);
      if (el) return el;
    } catch {
      // Ignore invalid selector in non-standard DOM shims
    }
  }
  return null;
}

/**
 * Query all matching elements across a list of selectors (deduplicated).
 */
function queryAllUnique(root, selectors) {
  if (!root || !Array.isArray(selectors)) return [];
  const seen = new Set();
  const results = [];
  for (const selector of selectors) {
    let nodes = [];
    try {
      nodes = Array.from(root.querySelectorAll(selector));
    } catch {
      nodes = [];
    }
    for (const node of nodes) {
      if (!seen.has(node)) {
        seen.add(node);
        results.push(node);
      }
    }
  }
  return results;
}

/**
 * Normalize a YouTube URL or embed iframe src into a clean watch/channel URL.
 */
function normalizeYouTubeUrl(rawUrl, baseUrl = DEFAULT_BASE_URL) {
  const resolved = resolveUrl(rawUrl, baseUrl);
  if (!resolved) return null;
  try {
    const parsed = new URL(resolved);
    const host = parsed.hostname.toLowerCase();
    if (!host.includes("youtube.com") && !host.includes("youtube-nocookie.com") && host !== "youtu.be") {
      return null;
    }
    const embedMatch = parsed.pathname.match(/^\/embed\/([A-Za-z0-9_-]{6,})/);
    if (embedMatch) {
      return `https://www.youtube.com/watch?v=${embedMatch[1]}`;
    }
    return resolved;
  } catch {
    return null;
  }
}

/**
 * Safely normalize legacy date strings into ISO-8601 UTC strings (or null).
 *
 * Supports:
 * - ISO-8601: `2022-08-19`, `2022-08-19T14:30:00Z`, `2022-08-19 14:30:00`
 * - Slash/dot/dash numeric: `YYYY/MM/DD`, `DD/MM/YYYY`, `DD.MM.YYYY`, `DD-MM-YYYY`
 *   (and disambiguates `MM/DD/YYYY` when middle field > 12)
 * - Named months: `August 19, 2022`, `Aug 19th, 2022`, `19 August 2022`, `19 Aug 2022`
 */
export function normalizeLegacyDate(input) {
  if (!input) return null;
  let text = cleanText(input);
  if (!text) return null;

  // Strip common labels, outer parentheses & weekday prefixes
  text = text
    .replace(/^(?:uploaded|published|posted|added|recorded|date)\s*(?:on)?\s*:?\s*/i, "")
    .replace(/^\((.+)\)$/, "$1")
    .replace(/^(?:mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)(?:day)?,?\s+/i, "")
    .trim();

  if (!text) return null;

  const buildIso = (year, month, day, hour = 0, minute = 0, second = 0) => {
    if (year < 1900 || year > 2100) return null;
    if (month < 1 || month > 12 || day < 1 || day > 31) return null;
    if (hour < 0 || hour > 23 || minute < 0 || minute > 59 || second < 0 || second > 59) {
      return null;
    }
    const dt = new Date(Date.UTC(year, month - 1, day, hour, minute, second));
    if (
      dt.getUTCFullYear() !== year ||
      dt.getUTCMonth() !== month - 1 ||
      dt.getUTCDate() !== day
    ) {
      return null;
    }
    const pad = (n) => String(n).padStart(2, "0");
    return `${year}-${pad(month)}-${pad(day)}T${pad(hour)}:${pad(minute)}:${pad(second)}Z`;
  };

  // 1. ISO-8601 with explicit timezone offset or Z
  const isoTzMatch = text.match(
    /^(\d{4})-(\d{1,2})-(\d{1,2})[T ](\d{1,2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})$/i
  );
  if (isoTzMatch) {
    const dt = new Date(text.replace(" ", "T"));
    if (!Number.isNaN(dt.getTime())) {
      return dt.toISOString().replace(/\.\d{3}Z$/, "Z");
    }
    return null;
  }

  // 2. YYYY-MM-DD / YYYY/MM/DD / YYYY.MM.DD with optional HH:MM(:SS)
  const ymdMatch = text.match(
    /^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:[T,\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?$/
  );
  if (ymdMatch) {
    return buildIso(
      Number(ymdMatch[1]),
      Number(ymdMatch[2]),
      Number(ymdMatch[3]),
      ymdMatch[4] ? Number(ymdMatch[4]) : 0,
      ymdMatch[5] ? Number(ymdMatch[5]) : 0,
      ymdMatch[6] ? Number(ymdMatch[6]) : 0
    );
  }

  // 3. DD/MM/YYYY, DD-MM-YYYY, DD.MM.YYYY (with MM/DD/YYYY fallback if 2nd > 12)
  const dmyMatch = text.match(
    /^(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})(?:[,\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?$/
  );
  if (dmyMatch) {
    const first = Number(dmyMatch[1]);
    const second = Number(dmyMatch[2]);
    const year = Number(dmyMatch[3]);
    const hour = dmyMatch[4] ? Number(dmyMatch[4]) : 0;
    const minute = dmyMatch[5] ? Number(dmyMatch[5]) : 0;
    const secondVal = dmyMatch[6] ? Number(dmyMatch[6]) : 0;

    let day = first;
    let month = second;
    if (second > 12 && first <= 12) {
      month = first;
      day = second;
    }
    return buildIso(year, month, day, hour, minute, secondVal);
  }

  // 3b. US MM/DD/YY (2-digit year 00..99 -> 2000 + yy; DD/MM/YY fallback if 1st > 12)
  const mdyShortMatch = text.match(
    /^(\d{1,2})[-/.](\d{1,2})[-/.](\d{2})(?:[,\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?$/
  );
  if (mdyShortMatch) {
    const first = Number(mdyShortMatch[1]);
    const second = Number(mdyShortMatch[2]);
    const year = 2000 + Number(mdyShortMatch[3]);
    const hour = mdyShortMatch[4] ? Number(mdyShortMatch[4]) : 0;
    const minute = mdyShortMatch[5] ? Number(mdyShortMatch[5]) : 0;
    const secondVal = mdyShortMatch[6] ? Number(mdyShortMatch[6]) : 0;

    let month = first;
    let day = second;
    if (first > 12 && second <= 12) {
      day = first;
      month = second;
    }
    return buildIso(year, month, day, hour, minute, secondVal);
  }

  // 4. Month DD, YYYY (e.g. "May 14, 2021" or "Jan 5th, 2020 14:30")
  const mdyNamed = text.match(
    /^([A-Za-z]+)\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})(?:[,\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?$/i
  );
  if (mdyNamed) {
    const month = MONTH_MAP[mdyNamed[1].toLowerCase()];
    if (month) {
      return buildIso(
        Number(mdyNamed[3]),
        month,
        Number(mdyNamed[2]),
        mdyNamed[4] ? Number(mdyNamed[4]) : 0,
        mdyNamed[5] ? Number(mdyNamed[5]) : 0,
        mdyNamed[6] ? Number(mdyNamed[6]) : 0
      );
    }
  }

  // 5. DD Month YYYY (e.g. "14 May 2021", "5th Jan, 2020")
  const dmyNamed = text.match(
    /^(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]+)\.?,?\s+(\d{4})(?:[,\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?$/i
  );
  if (dmyNamed) {
    const month = MONTH_MAP[dmyNamed[2].toLowerCase()];
    if (month) {
      return buildIso(
        Number(dmyNamed[3]),
        month,
        Number(dmyNamed[1]),
        dmyNamed[4] ? Number(dmyNamed[4]) : 0,
        dmyNamed[5] ? Number(dmyNamed[5]) : 0,
        dmyNamed[6] ? Number(dmyNamed[6]) : 0
      );
    }
  }

  return null;
}

/**
 * Extract key-value metadata pairs from legacy tables (th/td, two-column tr)
 * and definition lists (dt/dd).
 */
function extractMetadataMap(doc) {
  const map = new Map();
  if (!doc) return map;

  const setIfEmpty = (rawKey, element) => {
    const key = cleanText(rawKey).replace(/:$/, "").toLowerCase();
    if (!key || key.length > 60) return;
    if (!map.has(key)) {
      map.set(key, element);
    }
  };

  // Definition lists: <dt>Label</dt><dd>Value</dd>
  const dts = Array.from(doc.querySelectorAll("dt"));
  for (const dt of dts) {
    let sibling = dt.nextElementSibling;
    if (sibling && sibling.tagName && sibling.tagName.toLowerCase() === "dd") {
      setIfEmpty(dt.textContent, sibling);
    }
  }

  // Tables: <tr><th>Label</th><td>Value</td></tr> or <tr><td>Label:</td><td>Value</td></tr>
  const rows = Array.from(doc.querySelectorAll("tr"));
  for (const tr of rows) {
    const cells = Array.from(tr.children || []).filter((el) => {
      const tag = el.tagName ? el.tagName.toLowerCase() : "";
      return tag === "th" || tag === "td";
    });
    if (cells.length === 2) {
      const label = cleanText(cells[0].textContent);
      if (label && label.length <= 60) {
        setIfEmpty(label, cells[1]);
      }
    }
  }

  // Labeled rows: .meta-row / .field-row with .label + .value
  const metaRows = Array.from(doc.querySelectorAll(".meta-row, .field-row, .detail-row"));
  for (const row of metaRows) {
    const labelEl = row.querySelector(".label, .meta-label, .field-label, strong");
    const valEl = row.querySelector(".value, .meta-value, .field-value");
    if (labelEl && valEl && labelEl !== valEl) {
      setIfEmpty(labelEl.textContent, valEl);
    }
  }

  return map;
}

function getMetadataElement(metaMap, aliases) {
  for (const alias of aliases) {
    const exact = metaMap.get(alias);
    if (exact) return exact;
  }
  for (const [key, el] of metaMap.entries()) {
    for (const alias of aliases) {
      if (key.includes(alias)) return el;
    }
  }
  return null;
}

function extractUserIdFromUrl(url) {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    const pathMatch =
      parsed.pathname.match(/\/(?:concerthall\/)?(?:user|users|member|members|profile)\/(\d+)(?:\/|$)/i) ||
      parsed.pathname.match(/\/(?:concerthall\/)?music\/user\/(\d+)(?:\/|$)/i);
    if (pathMatch) return pathMatch[1];

    const queryId =
      parsed.searchParams.get("user_id") ||
      parsed.searchParams.get("uid") ||
      parsed.searchParams.get("member_id") ||
      parsed.searchParams.get("id");
    if (queryId && /^\d+$/.test(queryId)) return queryId;
  } catch {
    // Ignore
  }
  return null;
}

function extractFilenameFromUrl(url, fallback) {
  if (!url) return fallback;
  try {
    const parsed = new URL(url);
    const segments = parsed.pathname.split("/").filter(Boolean);
    if (segments.length > 0) {
      const last = decodeURIComponent(segments[segments.length - 1]);
      if (last && /\.[a-z0-9]{2,5}$/i.test(last)) {
        return last;
      }
    }
  } catch {
    // Ignore
  }
  return fallback;
}

/**
 * Extract a legacy recording ID from a `/concerthall/music/<id>` URL.
 */
export function extractRecordingIdFromUrl(url) {
  if (!url) return null;
  try {
    const parsed = new URL(url, DEFAULT_BASE_URL);
    const match = parsed.pathname.match(/\/concerthall\/music\/([^/?#]+)(?:\/|$)/i);
    if (!match) return null;
    const candidate = match[1].trim();
    if (!candidate || NON_RECORDING_MUSIC_SEGMENTS.has(candidate.toLowerCase())) {
      return null;
    }
    // Prefer numeric IDs or slug-with-id segments, reject obvious asset extensions
    if (/\.(?:css|js|png|jpg|jpeg|gif|svg|ico|pdf|mp3|wav|flac|mid|midi)$/i.test(candidate)) {
      return null;
    }
    return candidate;
  } catch {
    return null;
  }
}

/**
 * Extract a legacy playlist ID from a `/concerthall/playlist/listen/<id>` URL.
 */
export function extractPlaylistIdFromUrl(url) {
  if (!url) return null;
  try {
    const parsed = new URL(url, DEFAULT_BASE_URL);
    const match = parsed.pathname.match(/\/(?:concerthall\/)?playlist\/(?:listen\/)?(\d+)(?:\/|$)/i);
    return match ? match[1] : null;
  } catch {
    return null;
  }
}

/**
 * Strictly verifies whether the user is currently logged into legacy contrebombarde.com
 * and identifies their own username, userId, and profileUrl.
 *
 * Returns: { loggedIn: boolean, username: string|null, userId: string|null, profileUrl: string|null }
 */
export function parseLoggedInUser(doc, baseUrl = DEFAULT_BASE_URL) {
  const anonymous = {
    loggedIn: false,
    username: null,
    userId: null,
    profileUrl: null,
  };

  if (!doc || typeof doc.querySelector !== "function") {
    return anonymous;
  }

  const scriptVars = extractInlineScriptVars(doc);
  const logoutEl = queryFirst(doc, SELECTORS.auth.logoutLinks);
  const explicitUserEl = queryFirst(doc, SELECTORS.auth.username);

  // Strict authentication check: require a positive `logged_user_id` script var,
  // a logout link, OR an explicit logged-in user marker.
  if (!scriptVars.logged_user_id && !logoutEl && !explicitUserEl) {
    return anonymous;
  }

  let profileUrl = null;
  let userId = scriptVars.logged_user_id || null;
  let username = null;

  // Check explicit user marker attributes first
  if (explicitUserEl) {
    const attrUser =
      explicitUserEl.getAttribute?.("data-current-user") ||
      explicitUserEl.getAttribute?.("data-username");
    const attrId = explicitUserEl.getAttribute?.("data-user-id");
    const attrProfile = explicitUserEl.getAttribute?.("data-profile-url");
    if (cleanText(attrUser)) username = cleanText(attrUser);
    if (!userId && cleanText(attrId)) userId = cleanText(attrId);
    if (attrProfile) profileUrl = resolveUrl(attrProfile, baseUrl);
    if (!username) {
      const text = cleanText(explicitUserEl.textContent);
      if (text && !GENERIC_PROFILE_LINK_TEXT.has(text.toLowerCase())) {
        username = text;
      }
    }
    if (!profileUrl && explicitUserEl.tagName?.toLowerCase() === "a") {
      profileUrl = resolveUrl(explicitUserEl.getAttribute("href"), baseUrl);
    }
  }

  // Locate the authenticated user's own profile link
  const profileLinkEl = queryFirst(doc, SELECTORS.auth.profileLinks);
  if (profileLinkEl) {
    const href = profileLinkEl.getAttribute?.("href");
    const resolved = resolveUrl(href, baseUrl);
    if (resolved && !profileUrl) {
      profileUrl = resolved;
    }
    if (!userId) {
      userId =
        cleanText(profileLinkEl.getAttribute?.("data-user-id")) ||
        extractUserIdFromUrl(resolved);
    }
    if (!username) {
      const linkText = cleanText(profileLinkEl.textContent);
      if (linkText && !GENERIC_PROFILE_LINK_TEXT.has(linkText.toLowerCase())) {
        username = linkText;
      }
    }
  }

  // Fallback: check body/root data attributes if logout link was present
  if (!userId && doc.body) {
    const bodyId = cleanText(doc.body.getAttribute?.("data-user-id"));
    if (bodyId) userId = bodyId;
  }
  if (!userId && profileUrl) {
    userId = extractUserIdFromUrl(profileUrl);
  }

  // Derive canonical profile URL from userId when only `var logged_user_id` is present
  if (!profileUrl && userId) {
    const siteBase = scriptVars.base_url || baseUrl || DEFAULT_BASE_URL;
    const normalizedBase = siteBase.replace(/\/+$/, "");
    profileUrl = /\/concerthall$/i.test(normalizedBase)
      ? resolveUrl(`${normalizedBase}/user/${userId}`, baseUrl)
      : resolveUrl(`/concerthall/user/${userId}`, siteBase);
  }

  // Fallback username from profile URL slug if non-numeric
  if (!username && profileUrl) {
    try {
      const parsed = new URL(profileUrl);
      const slugMatch = parsed.pathname.match(/\/(?:concerthall\/)?(?:user|member)\/([^/?#]+)/i);
      if (slugMatch && !/^\d+$/.test(slugMatch[1])) {
        username = decodeURIComponent(slugMatch[1]);
      }
    } catch {
      // Ignore
    }
  }

  // If there was a login form and neither logout link nor profile/username/userId was resolved, stay logged out
  if (!logoutEl && !username && !profileUrl && !userId) {
    return anonymous;
  }

  return {
    loggedIn: true,
    username: username || null,
    userId: userId || null,
    profileUrl: profileUrl || null,
  };
}

/**
 * Parse a single sample set item element into { name, producer, official_url }.
 */
function parseSampleSetItem(itemEl, baseUrl) {
  if (!itemEl) return null;

  let name = cleanText(itemEl.getAttribute?.("data-sample-set-name"));
  let producer = cleanText(itemEl.getAttribute?.("data-sample-set-producer"));
  let officialUrl = resolveUrl(itemEl.getAttribute?.("data-official-url"), baseUrl);

  // Table row with multiple columns: [Name, Producer, Link?]
  if (itemEl.tagName?.toLowerCase() === "tr") {
    const cells = Array.from(itemEl.querySelectorAll("td"));
    if (cells.length >= 1 && !name) {
      name = cleanText(cells[0].textContent);
    }
    if (cells.length >= 2 && !producer) {
      producer = cleanText(cells[1].textContent);
    }
    if (!officialUrl) {
      const link = itemEl.querySelector('a[href^="http"]');
      if (link) officialUrl = resolveUrl(link.getAttribute("href"), baseUrl);
    }
  } else {
    if (!name) {
      const nameEl = queryFirst(itemEl, SELECTORS.profile.sampleSetName);
      if (nameEl) name = cleanText(nameEl.textContent);
    }
    if (!producer) {
      const prodEl = queryFirst(itemEl, SELECTORS.profile.sampleSetProducer);
      if (prodEl && prodEl.textContent !== name) {
        producer = cleanText(prodEl.textContent);
      }
    }
    if (!officialUrl) {
      const link = itemEl.querySelector("a[href]");
      if (link) {
        const resolved = resolveUrl(link.getAttribute("href"), baseUrl);
        if (resolved && !/contrebombarde\.com/i.test(resolved)) {
          officialUrl = resolved;
        }
      }
    }
  }

  // Fallback to full text parsing: e.g. "Rotterdam Laurenskerk (Sonus Paradisi)"
  if (!name) {
    const raw = cleanText(itemEl.textContent);
    if (!raw) return null;
    const parenMatch = raw.match(/^(.+?)\s*\(([^()]+)\)\s*$/);
    if (parenMatch) {
      name = cleanText(parenMatch[1]);
      if (!producer) producer = cleanText(parenMatch[2]);
    } else {
      const dashMatch = raw.match(/^(.+?)\s+[–—-]\s+(.+)$/);
      if (dashMatch && !producer) {
        name = cleanText(dashMatch[1]);
        producer = cleanText(dashMatch[2]);
      } else {
        name = raw;
      }
    }
  } else if (!producer) {
    // Strip trailing "(Producer)" if it ended up inside the name (ignore pure years like "(2010)" or "(1640, 1772)")
    const parenMatch = name.match(/^(.+?)\s*\(([^()]+)\)\s*$/);
    if (parenMatch && /[a-zA-Z]/.test(parenMatch[2])) {
      name = cleanText(parenMatch[1]);
      producer = cleanText(parenMatch[2]);
    }
  }

  if (!name) return null;
  return {
    name,
    producer: producer || "",
    official_url: officialUrl || "",
  };
}

/**
 * Parse the legacy user profile page (`/concerthall/user/<id>`) for username, bio,
 * hardware/VPO setup, links, avatar, owned sample sets, and links to uploads & playlists.
 *
 * Returns:
 * {
 *   profile_username, bio, location, vpo_setup, website_url, youtube_url,
 *   owned_sample_sets: [{name, producer, official_url}],
 *   uploadsUrl, playlistsUrl, avatarUrl
 * }
 */
export function parseProfileAndSampleSets(doc, baseUrl = DEFAULT_BASE_URL) {
  const result = {
    profile_username: "",
    bio: "",
    location: "",
    vpo_setup: "",
    website_url: "",
    youtube_url: "",
    owned_sample_sets: [],
    uploadsUrl: null,
    playlistsUrl: null,
    avatarUrl: null,
  };

  if (!doc || typeof doc.querySelector !== "function") {
    return result;
  }

  const scriptVars = extractInlineScriptVars(doc);
  const metaMap = extractMetadataMap(doc);

  // Profile username (e.g. `.section_title h1` -> "User: WAF80" -> "WAF80")
  const usernameHeadingEl = queryFirst(doc, SELECTORS.profile.usernameHeading);
  if (usernameHeadingEl) {
    const rawHeading = cleanText(usernameHeadingEl.textContent);
    if (rawHeading) {
      result.profile_username = cleanText(rawHeading.replace(/^user\s*:\s*/i, ""));
    }
  }

  // Avatar URL (e.g. `.user_page_photo` background-image or <img>)
  const avatarEl = queryFirst(doc, SELECTORS.profile.avatar);
  if (avatarEl) {
    const srcAttr = avatarEl.getAttribute?.("src");
    if (srcAttr) {
      result.avatarUrl = resolveAssetUrl(srcAttr, doc, baseUrl, scriptVars);
    } else {
      const styleAttr = avatarEl.getAttribute?.("style") || "";
      const bgMatch = styleAttr.match(/background-image\s*:\s*url\(\s*(['"]?)([^'")]+)\1\s*\)/i);
      if (bgMatch && bgMatch[2]) {
        result.avatarUrl = resolveAssetUrl(bgMatch[2], doc, baseUrl, scriptVars);
      }
    }
  }

  // Bio: explicit selectors first, then dashed-border div inside #con_user_info before Hardware profile
  const explicitBioEl = queryFirst(doc, SELECTORS.profile.bio);
  if (explicitBioEl) {
    result.bio = extractMultilineText(explicitBioEl);
  }
  const conUserInfo = doc.querySelector("#con_user_info");
  if (!result.bio && conUserInfo) {
    let foundBio = "";
    let reachedHardware = false;
    const walkForBio = (node) => {
      if (!node || foundBio || reachedHardware) return;
      const children = Array.from(node.children || []);
      for (const child of children) {
        if (foundBio || reachedHardware) break;
        const tag = (child.tagName || "").toLowerCase();
        if (tag === "table") continue;
        if (/^h[1-6]$/.test(tag) && /hardware\s*profile/i.test(cleanText(child.textContent))) {
          reachedHardware = true;
          break;
        }
        if (tag === "div") {
          const styleAttr = (child.getAttribute?.("style") || "").toLowerCase();
          if (styleAttr.includes("dashed")) {
            const txt = extractMultilineText(child);
            if (txt) {
              foundBio = txt;
              break;
            }
          }
          walkForBio(child);
        }
      }
    };
    walkForBio(conUserInfo);
    if (foundBio) {
      result.bio = foundBio;
    }
  }
  if (!result.bio) {
    const bioMetaEl = getMetadataElement(metaMap, ["bio", "biography", "about me", "about"]);
    if (bioMetaEl) result.bio = extractMultilineText(bioMetaEl);
  }

  // Location
  const locationEl =
    queryFirst(doc, SELECTORS.profile.location) ||
    getMetadataElement(metaMap, ["location", "country", "city", "from"]);
  if (locationEl) result.location = cleanText(locationEl.textContent);

  // Owned sample sets helper
  const seenSets = new Set();
  const addSampleSet = (entry) => {
    if (!entry || !entry.name) return;
    const key = entry.name.toLowerCase();
    if (seenSets.has(key)) return;
    seenSets.add(key);
    result.owned_sample_sets.push(entry);
  };

  // Hardware profile table inside #con_user_info (for both `vpo_setup` and `Sample Set(s)`)
  let hardwareTable = null;
  const hwScope = conUserInfo || doc;
  const hwHeadings = Array.from(hwScope.querySelectorAll("h1, h2, h3, h4, h5"));
  for (const heading of hwHeadings) {
    if (/hardware\s*profile/i.test(cleanText(heading.textContent))) {
      let sibling = heading.nextElementSibling;
      while (sibling) {
        if (sibling.tagName?.toLowerCase() === "table") {
          hardwareTable = sibling;
          break;
        }
        sibling = sibling.nextElementSibling;
      }
      if (hardwareTable) break;
    }
  }
  if (!hardwareTable && conUserInfo) {
    hardwareTable = conUserInfo.querySelector("table");
  }

  if (hardwareTable) {
    const hwLines = [];
    const rows = Array.from(hardwareTable.querySelectorAll("tr"));
    for (const tr of rows) {
      const cells = Array.from(tr.children || []).filter((el) => {
        const tag = (el.tagName || "").toLowerCase();
        return tag === "th" || tag === "td";
      });
      if (cells.length < 2) continue;

      const label = cleanText(cells[0].textContent).replace(/:$/, "").trim();
      const valCell = cells[1];
      if (!label) continue;

      if (/^sample\s*set(?:\(s\)|s)?$/i.test(label)) {
        const links = Array.from(valCell.querySelectorAll("a[href]"));
        if (links.length > 0) {
          for (const a of links) {
            const name = cleanText(a.textContent);
            const officialUrl = resolveUrl(a.getAttribute?.("href"), baseUrl) || "";
            if (name) {
              addSampleSet({ name, producer: "", official_url: officialUrl });
            }
          }
        } else {
          const rawLines = extractMultilineText(valCell)
            .split("\n")
            .map((l) => cleanText(l))
            .filter(Boolean);
          for (const line of rawLines) {
            addSampleSet({ name: line, producer: "", official_url: "" });
          }
        }
      } else {
        const valueLines = extractMultilineText(valCell)
          .split("\n")
          .map((l) => cleanText(l))
          .filter(Boolean);
        if (valueLines.length > 0) {
          hwLines.push(`${label}: ${valueLines.join(", ")}`);
        }
      }
    }

    if (hwLines.length > 0) {
      result.vpo_setup = hwLines.join("\n");
    }
  }

  // Fallback VPO setup (when no Hardware profile table is present)
  if (!result.vpo_setup) {
    const setupEl =
      queryFirst(doc, SELECTORS.profile.vpoSetup) ||
      getMetadataElement(metaMap, ["vpo setup", "vpo", "setup", "console", "equipment", "hardware", "system"]);
    if (setupEl) result.vpo_setup = extractMultilineText(setupEl);
  }

  // Website URL
  const websiteLinkEl =
    queryFirst(doc, SELECTORS.profile.websiteLink) ||
    getMetadataElement(metaMap, ["website", "homepage", "web", "personal site"])?.querySelector?.("a[href]") ||
    getMetadataElement(metaMap, ["website", "homepage", "web", "personal site"]);
  if (websiteLinkEl) {
    const rawHref = websiteLinkEl.getAttribute?.("href") || cleanText(websiteLinkEl.textContent);
    const resolved = resolveUrl(rawHref, baseUrl);
    if (resolved && !/contrebombarde\.com/i.test(resolved) && !/youtu(\.be|be\.com)/i.test(resolved)) {
      result.website_url = resolved;
    }
  }

  // YouTube URL
  const ytEl =
    queryFirst(doc, SELECTORS.profile.youtubeLink) ||
    getMetadataElement(metaMap, ["youtube", "youtube channel"])?.querySelector?.("a[href]") ||
    getMetadataElement(metaMap, ["youtube", "youtube channel"]);
  if (ytEl) {
    const rawYt = ytEl.getAttribute?.("href") || cleanText(ytEl.textContent);
    const normalizedYt = normalizeYouTubeUrl(rawYt, baseUrl);
    if (normalizedYt) result.youtube_url = normalizedYt;
  }

  // Fallback Owned sample sets (synthetic / alternate profile layouts)
  if (result.owned_sample_sets.length === 0) {
    let sampleSetItems = queryAllUnique(doc, SELECTORS.profile.sampleSetItems);

    // Fallback: look for a heading mentioning "Sample Set" or "Organs" followed by a list/table
    if (sampleSetItems.length === 0) {
      const headings = Array.from(doc.querySelectorAll("h1, h2, h3, h4, h5, dt, th"));
      for (const heading of headings) {
        const text = cleanText(heading.textContent).toLowerCase();
        if (/(?:owned\s+)?sample\s*sets?|my\s+organs|organs\s+owned/i.test(text)) {
          const next = heading.nextElementSibling;
          if (next) {
            const listItems = Array.from(next.querySelectorAll("li, tbody tr"));
            if (listItems.length > 0) {
              sampleSetItems = listItems;
              break;
            }
            // Comma- or newline-separated text inside a dd/td/p
            const rawList = cleanMultilineText(next.textContent);
            if (rawList) {
              const parts = rawList.includes("\n")
                ? rawList.split("\n")
                : rawList.split(/[,;]+/);
              for (const part of parts) {
                const cleaned = cleanText(part);
                if (cleaned) {
                  const parenMatch = cleaned.match(/^(.+?)\s*\(([^()]+)\)\s*$/);
                  if (parenMatch && /[a-zA-Z]/.test(parenMatch[2])) {
                    addSampleSet({
                      name: cleanText(parenMatch[1]),
                      producer: cleanText(parenMatch[2]),
                      official_url: "",
                    });
                  } else {
                    addSampleSet({ name: cleaned, producer: "", official_url: "" });
                  }
                }
              }
            }
          }
        }
      }
    }

    for (const itemEl of sampleSetItems) {
      // Skip table header rows
      if (itemEl.tagName?.toLowerCase() === "tr" && itemEl.querySelector("th") && !itemEl.querySelector("td")) {
        continue;
      }
      addSampleSet(parseSampleSetItem(itemEl, baseUrl));
    }
  }

  // Uploads URL
  const uploadCandidates = queryAllUnique(doc, SELECTORS.profile.uploadsLinks);
  for (const el of uploadCandidates) {
    const resolved = resolveUrl(el.getAttribute?.("href"), baseUrl);
    if (
      resolved &&
      !/\/uploads_images\//i.test(resolved) &&
      !/\.(?:mp3|flac|wav|ogg|m4a|jpg|jpeg|png|gif|mid|midi)$/i.test(resolved)
    ) {
      result.uploadsUrl = resolved;
      break;
    }
  }
  if (!result.uploadsUrl) {
    const allLinks = Array.from(doc.querySelectorAll("a[href]"));
    for (const link of allLinks) {
      const label = cleanText(link.textContent).toLowerCase();
      if (/^(?:my\s+)?(?:uploads|recordings|music|all\s+uploads|all\s+recordings)(?:\s*\(\d+\))?$/.test(label)) {
        const resolved = resolveUrl(link.getAttribute("href"), baseUrl);
        if (resolved) {
          result.uploadsUrl = resolved;
          break;
        }
      }
    }
  }

  // Playlists URL
  const playlistCandidates = queryAllUnique(doc, SELECTORS.profile.playlistsLinks);
  for (const el of playlistCandidates) {
    const resolved = resolveUrl(el.getAttribute?.("href"), baseUrl);
    if (resolved) {
      result.playlistsUrl = resolved;
      break;
    }
  }
  if (!result.playlistsUrl) {
    const allLinks = Array.from(doc.querySelectorAll("a[href]"));
    for (const link of allLinks) {
      const label = cleanText(link.textContent).toLowerCase();
      if (/^(?:my\s+)?playlists(?:\s*\(\d+\))?$/.test(label)) {
        const resolved = resolveUrl(link.getAttribute("href"), baseUrl);
        if (resolved) {
          result.playlistsUrl = resolved;
          break;
        }
      }
    }
  }

  return result;
}

/**
 * Parse a user's legacy uploads list page (`/concerthall/user/<id>/uploads` or `.../uploads/view_all`)
 * for recording metadata, the `View All` link, and pagination.
 *
 * Returns:
 * {
 *   items: [{
 *     external_source_id, title, url, composer_name,
 *     organ_name, organ_url, period_genre_name,
 *     dateText, original_published_at
 *   }],
 *   viewAllUrl: string|null,
 *   nextPageUrl: string|null
 * }
 */
export function parseUploadsList(doc, baseUrl = DEFAULT_BASE_URL) {
  const result = {
    items: [],
    viewAllUrl: null,
    nextPageUrl: null,
  };

  if (!doc || typeof doc.querySelector !== "function") {
    return result;
  }

  // Extract `View All` link (`#view_all_but a` -> .../uploads/view_all) when present
  const viewAllEl = queryFirst(doc, SELECTORS.uploads.viewAllLinks);
  if (viewAllEl) {
    result.viewAllUrl = resolveUrl(viewAllEl.getAttribute?.("href"), baseUrl);
  }

  const itemsById = new Map();

  const upsertItem = ({
    external_source_id,
    title = "",
    url = "",
    composer_name = "",
    organ_name = "",
    organ_url = "",
    period_genre_name = "",
    dateText = "",
    original_published_at = null,
  }) => {
    if (!external_source_id || !url) return;
    const parsedPublishedAt = original_published_at || normalizeLegacyDate(dateText) || null;
    const existing = itemsById.get(external_source_id);
    if (!existing) {
      itemsById.set(external_source_id, {
        external_source_id,
        title: title || `Recording ${external_source_id}`,
        url,
        composer_name: composer_name || "",
        organ_name: organ_name || "",
        organ_url: organ_url || "",
        period_genre_name: period_genre_name || "",
        dateText: dateText || "",
        original_published_at: parsedPublishedAt,
      });
    } else {
      if ((!existing.title || existing.title === `Recording ${external_source_id}`) && title) {
        existing.title = title;
      }
      if (!existing.composer_name && composer_name) existing.composer_name = composer_name;
      if (!existing.organ_name && organ_name) existing.organ_name = organ_name;
      if (!existing.organ_url && organ_url) existing.organ_url = organ_url;
      if (!existing.period_genre_name && period_genre_name) {
        existing.period_genre_name = period_genre_name;
      }
      if (!existing.dateText && dateText) existing.dateText = dateText;
      if (!existing.original_published_at && parsedPublishedAt) {
        existing.original_published_at = parsedPublishedAt;
      }
    }
  };

  // Primary path: real Contrebombarde `#con_user_uploads table.view_table`
  const viewTable = queryFirst(doc, SELECTORS.uploads.table);
  if (viewTable) {
    const col = { title: 1, composer: 2, organ: 3, genre: 4, added: 5 };
    const rows = Array.from(viewTable.querySelectorAll("tr"));

    // Detect header column positions dynamically if a <th> row exists
    for (const tr of rows) {
      const ths = Array.from(tr.children || []).filter(
        (el) => (el.tagName || "").toLowerCase() === "th"
      );
      if (ths.length >= 2) {
        ths.forEach((th, idx) => {
          const h = cleanText(th.textContent).toLowerCase();
          if (h === "title") col.title = idx;
          else if (h === "composer") col.composer = idx;
          else if (h === "organ") col.organ = idx;
          else if (h === "genre" || h === "period" || h === "period/genre") col.genre = idx;
          else if (h === "added" || h === "date" || h === "uploaded") col.added = idx;
        });
        break;
      }
    }

    for (const tr of rows) {
      const cells = Array.from(tr.children || []).filter(
        (el) => (el.tagName || "").toLowerCase() === "td"
      );
      if (cells.length < 2) continue;

      const titleCell = cells[col.title] || tr;
      const linkEl =
        queryFirst(titleCell, SELECTORS.uploads.recordingLinks) ||
        queryFirst(tr, SELECTORS.uploads.recordingLinks);
      if (!linkEl) continue;

      const resolvedUrl = resolveUrl(linkEl.getAttribute?.("href"), baseUrl);
      const externalId = extractRecordingIdFromUrl(resolvedUrl);
      if (!externalId || !resolvedUrl) continue;

      // Read strictly from the recording link so views/comments/ranking notes are ignored
      const title = cleanText(linkEl.textContent) || cleanText(linkEl.getAttribute?.("title"));
      const composerName =
        col.composer >= 0 && cells[col.composer]
          ? cleanText(cells[col.composer].textContent)
          : "";

      let organName = "";
      let organUrl = "";
      const organCell = col.organ >= 0 ? cells[col.organ] : null;
      if (organCell) {
        const organLink = organCell.querySelector?.("a[href]");
        if (organLink) {
          organName = cleanText(organLink.textContent);
          organUrl = resolveUrl(organLink.getAttribute?.("href"), baseUrl) || "";
        } else {
          organName = cleanText(organCell.textContent);
        }
      }

      const periodGenreName =
        col.genre >= 0 && cells[col.genre] ? cleanText(cells[col.genre].textContent) : "";
      const dateText =
        col.added >= 0 && cells[col.added] ? cleanText(cells[col.added].textContent) : "";

      upsertItem({
        external_source_id: externalId,
        title,
        url: resolvedUrl,
        composer_name: composerName,
        organ_name: organName,
        organ_url: organUrl,
        period_genre_name: periodGenreName,
        dateText,
        original_published_at: normalizeLegacyDate(dateText),
      });
    }
  } else {
    // Fallback Pass 1: structured containers (rows, cards, list items)
    const containers = queryAllUnique(doc, SELECTORS.uploads.itemContainers);
    for (const container of containers) {
      const linkEl = queryFirst(container, SELECTORS.uploads.recordingLinks);
      if (!linkEl) continue;

      const resolvedUrl = resolveUrl(linkEl.getAttribute?.("href"), baseUrl);
      const externalId =
        cleanText(container.getAttribute?.("data-recording-id")) ||
        extractRecordingIdFromUrl(resolvedUrl);
      if (!externalId || !resolvedUrl) continue;

      const titleEl = queryFirst(container, SELECTORS.uploads.itemTitle) || linkEl;
      const title = cleanText(titleEl.textContent) || cleanText(linkEl.getAttribute?.("title"));

      let dateText = "";
      const dateEl = queryFirst(container, SELECTORS.uploads.itemDate);
      if (dateEl) {
        dateText =
          cleanText(dateEl.getAttribute?.("datetime")) || cleanText(dateEl.textContent);
      } else if (container.tagName?.toLowerCase() === "tr") {
        // Check table cells for a date-like string
        const cells = Array.from(container.querySelectorAll("td"));
        for (const cell of cells) {
          const txt = cleanText(cell.textContent);
          if (txt && normalizeLegacyDate(txt)) {
            dateText = txt;
            break;
          }
        }
      }

      upsertItem({
        external_source_id: externalId,
        title,
        url: resolvedUrl,
        dateText,
        original_published_at: normalizeLegacyDate(dateText),
      });
    }

    // Fallback Pass 2: catch any standalone `/concerthall/music/<id>` links not inside a matched container
    const allRecordingLinks = queryAllUnique(doc, SELECTORS.uploads.recordingLinks);
    for (const linkEl of allRecordingLinks) {
      const resolvedUrl = resolveUrl(linkEl.getAttribute?.("href"), baseUrl);
      const externalId = extractRecordingIdFromUrl(resolvedUrl);
      if (!externalId || !resolvedUrl) continue;

      const title = cleanText(linkEl.textContent) || cleanText(linkEl.getAttribute?.("title"));
      upsertItem({
        external_source_id: externalId,
        title,
        url: resolvedUrl,
      });
    }
  }

  result.items = Array.from(itemsById.values());

  // Pagination: find next page link
  const nextCandidates = queryAllUnique(doc, SELECTORS.uploads.nextPage);
  for (const link of nextCandidates) {
    const cls = (link.getAttribute?.("class") || "").toLowerCase();
    const ariaDisabled = (link.getAttribute?.("aria-disabled") || "").toLowerCase();
    if (cls.includes("disabled") || ariaDisabled === "true") continue;

    const rel = (link.getAttribute?.("rel") || "").toLowerCase();
    const text = cleanText(link.textContent).toLowerCase();
    const isExplicitNext =
      rel === "next" ||
      cls.includes("next") ||
      /^(?:next|next\s*page|older|›|»|>|next\s*[»›>])$/.test(text);

    if (isExplicitNext) {
      const resolved = resolveUrl(link.getAttribute?.("href"), baseUrl);
      if (resolved) {
        result.nextPageUrl = resolved;
        break;
      }
    }
  }

  return result;
}

/**
 * Parse a user's legacy playlists list page (`/concerthall/user/<id>/playlists`).
 *
 * Returns:
 * { playlists: [{ external_source_id, title, url, pieceCount }] }
 */
export function parsePlaylistsList(doc, baseUrl = DEFAULT_BASE_URL) {
  const result = {
    playlists: [],
  };

  if (!doc || typeof doc.querySelector !== "function") {
    return result;
  }

  const seenIds = new Set();
  const table = queryFirst(doc, SELECTORS.playlists.table);

  if (table) {
    const col = { link: 0, name: 1, pieces: 2 };
    const headerRows = Array.from(table.querySelectorAll("thead tr, tr"));
    for (const tr of headerRows) {
      const ths = Array.from(tr.children || []).filter(
        (el) => (el.tagName || "").toLowerCase() === "th"
      );
      if (ths.length >= 2) {
        ths.forEach((th, idx) => {
          const h = cleanText(th.textContent).toLowerCase();
          if (h.includes("playlist name") || h === "name" || h === "title") col.name = idx;
          else if (h.includes("piece") || h.includes("track") || h.includes("count")) col.pieces = idx;
        });
        break;
      }
    }

    const bodyRows = Array.from(table.querySelectorAll("tbody tr"));
    const rows = bodyRows.length > 0 ? bodyRows : Array.from(table.querySelectorAll("tr"));

    for (const tr of rows) {
      const cells = Array.from(tr.children || []).filter(
        (el) => (el.tagName || "").toLowerCase() === "td"
      );
      if (cells.length < 2) continue;

      const linkEl = queryFirst(tr, SELECTORS.playlists.playlistLinks);
      if (!linkEl) continue;

      const resolvedUrl = resolveUrl(linkEl.getAttribute?.("href"), baseUrl);
      const externalId = extractPlaylistIdFromUrl(resolvedUrl);
      if (!externalId || !resolvedUrl || seenIds.has(externalId)) continue;

      const nameCell = cells[col.name] || cells[1];
      const rawTitleLines = extractMultilineText(nameCell)
        .split("\n")
        .map((line) => cleanText(line))
        .filter((line) => line && !/^ranked\s+#/i.test(line));
      const title = cleanText(
        rawTitleLines.join(" ").replace(/\s*Ranked\s+#\d+.*$/i, "")
      );

      let pieceCount = 0;
      const piecesCell = cells[col.pieces];
      if (piecesCell) {
        const parsedCount = Number.parseInt(cleanText(piecesCell.textContent), 10);
        if (!Number.isNaN(parsedCount) && parsedCount >= 0) {
          pieceCount = parsedCount;
        }
      }

      seenIds.add(externalId);
      result.playlists.push({
        external_source_id: externalId,
        title: title || `Playlist ${externalId}`,
        url: resolvedUrl,
        pieceCount,
      });
    }
  } else {
    // Fallback: standalone playlist links
    const links = queryAllUnique(doc, SELECTORS.playlists.playlistLinks);
    for (const linkEl of links) {
      const resolvedUrl = resolveUrl(linkEl.getAttribute?.("href"), baseUrl);
      const externalId = extractPlaylistIdFromUrl(resolvedUrl);
      if (!externalId || !resolvedUrl || seenIds.has(externalId)) continue;

      const title = cleanText(linkEl.textContent) || cleanText(linkEl.getAttribute?.("title"));
      seenIds.add(externalId);
      result.playlists.push({
        external_source_id: externalId,
        title: title && title.toLowerCase() !== "listen" ? title : `Playlist ${externalId}`,
        url: resolvedUrl,
        pieceCount: 0,
      });
    }
  }

  return result;
}

/**
 * Parse a single legacy playlist detail page (`/concerthall/playlist/listen/<id>`).
 *
 * Returns:
 * {
 *   external_source_id: string|null,
 *   title: string,
 *   tracks: [{ external_source_id, title, artist, audio_url, page_url }]
 * }
 */
export function parsePlaylistDetail(doc, baseUrl = DEFAULT_BASE_URL, externalId = null) {
  const result = {
    external_source_id: externalId ? String(externalId) : null,
    title: "",
    tracks: [],
  };

  if (!doc || typeof doc.querySelector !== "function") {
    return result;
  }

  const scriptVars = extractInlineScriptVars(doc);

  if (!result.external_source_id) {
    if (scriptVars.playlist_id) {
      result.external_source_id = scriptVars.playlist_id;
    } else {
      const canonical =
        doc.querySelector('link[rel="canonical"]')?.getAttribute?.("href") ||
        doc.querySelector('meta[property="og:url"]')?.getAttribute?.("content") ||
        baseUrl;
      result.external_source_id = extractPlaylistIdFromUrl(canonical);
    }
  }

  const titleEl = queryFirst(doc, SELECTORS.playlists.detailTitle);
  if (titleEl) {
    result.title = cleanText(titleEl.textContent);
  }

  const rawTracks = extractZAudioTracks(doc);
  for (const raw of rawTracks) {
    const pageUrl = resolveUrl(raw.pageLink || raw.page_url || "", baseUrl) || "";
    const audioUrl = resolveUrl(raw.url || raw.audio_url || "", baseUrl) || "";
    if (audioUrl && isIgnoredAudioUrl(audioUrl)) continue;

    let trackExtId = extractRecordingIdFromUrl(pageUrl);
    if (!trackExtId && raw.recordView) {
      const rvMatch = String(raw.recordView).match(/\/record_view\/(\d+)/i);
      if (rvMatch) trackExtId = rvMatch[1];
    }
    if (!trackExtId && audioUrl) {
      const auMatch = audioUrl.match(/\/uploads\/(\d+)\//i);
      if (auMatch) trackExtId = auMatch[1];
    }

    result.tracks.push({
      external_source_id: trackExtId || null,
      title: cleanText(raw.title || ""),
      artist: cleanText(raw.artist || ""),
      audio_url: audioUrl,
      page_url: pageUrl,
    });
  }

  return result;
}

/**
 * Parse a single legacy recording detail page (`/concerthall/music/<id>`).
 *
 * Returns:
 * {
 *   external_source_id, title, uploader_user_id, uploader_username,
 *   composer_name, catalogue_number, sample_sets,
 *   vpo_software_name, vpo_software_version, period_genre_name,
 *   acoustics, is_live_performance, registration_notes,
 *   description, tags, score_url, youtube_url, original_published_at,
 *   audio_url, audio_filename, midi_url, midi_filename
 * }
 */
export function parseRecordingDetail(doc, baseUrl = DEFAULT_BASE_URL, externalId = null) {
  const result = {
    external_source_id: externalId ? String(externalId) : null,
    title: "",
    uploader_user_id: null,
    uploader_username: "",
    composer_name: "",
    catalogue_number: "",
    sample_sets: [],
    vpo_software_name: "",
    vpo_software_version: "",
    period_genre_name: "",
    acoustics: "",
    is_live_performance: false,
    registration_notes: "",
    description: "",
    tags: [],
    score_url: "",
    youtube_url: "",
    original_published_at: null,
    audio_url: null,
    audio_filename: null,
    midi_url: null,
    midi_filename: null,
  };

  if (!doc || typeof doc.querySelector !== "function") {
    return result;
  }

  const scriptVars = extractInlineScriptVars(doc);

  // Infer external_source_id if not provided
  if (!result.external_source_id) {
    const musicPathVal = cleanText(doc.querySelector("#music_path")?.getAttribute?.("value"));
    if (scriptVars.fk_music_id) {
      result.external_source_id = scriptVars.fk_music_id;
    } else if (musicPathVal) {
      result.external_source_id = musicPathVal;
    } else {
      const canonical =
        doc.querySelector('link[rel="canonical"]')?.getAttribute?.("href") ||
        doc.querySelector('meta[property="og:url"]')?.getAttribute?.("content") ||
        baseUrl;
      result.external_source_id = extractRecordingIdFromUrl(canonical);
    }
  }

  // Scope metadata extraction to `.side_containers.details` when present so hidden
  // `.similar_pieces`, `.same_piece`, and `.same_organ` sidebars never pollute fields.
  const detailsRoot = queryFirst(doc, SELECTORS.recording.detailsContainer);
  const metaRoot = detailsRoot || doc;
  const metaMap = extractMetadataMap(metaRoot);

  // Title
  const titleEl = queryFirst(doc, SELECTORS.recording.title);
  if (titleEl) {
    result.title = cleanText(titleEl.textContent);
  }
  if (!result.title) {
    const ogTitle = doc.querySelector('meta[property="og:title"]')?.getAttribute?.("content");
    const docTitle = doc.title || "";
    result.title = cleanText(ogTitle || docTitle)
      .replace(/^Concert\s+Hall\s+Piece\s*:\s*/i, "")
      .replace(/\s*[|\-–—]\s*Contrebombarde.*$/i, "")
      .trim();
  }

  // Uploader user ID & username
  if (scriptVars.fk_user_id) {
    result.uploader_user_id = scriptVars.fk_user_id;
  }
  const uploadedByEl = getMetadataElement(metaMap, [
    "uploaded by",
    "organist",
    "performer",
    "played by",
  ]);
  if (uploadedByEl) {
    const userLinks = Array.from(uploadedByEl.querySelectorAll?.("a[href]") || []).filter((a) => {
      const href = a.getAttribute?.("href") || "";
      return !/\/feed\//i.test(href);
    });
    const userLink = userLinks.find((a) => /\/user\/\d+/i.test(a.getAttribute?.("href") || "")) || userLinks[0] || null;
    if (userLink) {
      const linkText = cleanText(userLink.textContent);
      if (linkText) result.uploader_username = linkText;
      if (!result.uploader_user_id) {
        const resolvedUserUrl = resolveUrl(userLink.getAttribute?.("href"), baseUrl);
        const extractedId = extractUserIdFromUrl(resolvedUserUrl);
        if (extractedId) result.uploader_user_id = extractedId;
      }
    }
    if (!result.uploader_username) {
      const stripped = cleanText(uploadedByEl.textContent)
        .replace(/\([^)]*\)/g, "")
        .trim();
      if (stripped) result.uploader_username = stripped;
    }
  }

  // Composer (ignore RSS /feed/search/composer/... icon links with empty text)
  const composerMetaEl = getMetadataElement(metaMap, ["composer", "author"]);
  if (composerMetaEl && cleanText(composerMetaEl.textContent)) {
    result.composer_name = cleanText(composerMetaEl.textContent);
  }
  if (!result.composer_name) {
    const composerCandidates = queryAllUnique(metaRoot, SELECTORS.recording.composer);
    for (const el of composerCandidates) {
      const href = el.getAttribute?.("href") || "";
      if (/\/feed\//i.test(href)) continue;
      const text = cleanText(el.textContent);
      if (text) {
        result.composer_name = text;
        break;
      }
    }
  }

  // Catalogue number (BWV, Op., BuxWV, etc.)
  const catEl =
    queryFirst(metaRoot, SELECTORS.recording.catalogueNumber) ||
    getMetadataElement(metaMap, [
      "catalogue",
      "catalog",
      "catalogue number",
      "catalog number",
      "opus",
      "work number",
      "bwv",
    ]);
  if (catEl) {
    result.catalogue_number = cleanText(catEl.textContent);
  }

  // Sample Producer + Sample Set -> [{ name, producer, official_url }]
  const sampleProducerEl = getMetadataElement(metaMap, [
    "sample producer",
    "producer",
    "sample maker",
    "organ maker",
  ]);
  const sampleProducer = cleanText(sampleProducerEl?.textContent);

  const sampleSetSeen = new Set();
  const addSampleSet = (rawName, { producer = sampleProducer, officialUrl = "" } = {}) => {
    const cleaned = cleanText(rawName);
    if (!cleaned) return;
    const parts = cleaned.split(/[;\n]+/);
    for (const part of parts) {
      const name = cleanText(part);
      if (name && !sampleSetSeen.has(name.toLowerCase())) {
        sampleSetSeen.add(name.toLowerCase());
        result.sample_sets.push({
          name,
          producer: cleanText(producer),
          official_url: officialUrl || "",
        });
      }
    }
  };

  const metaSetEl = getMetadataElement(metaMap, [
    "sample set",
    "sample sets",
    "sampleset",
    "organ",
    "instrument",
  ]);
  if (metaSetEl) {
    const links = Array.from(metaSetEl.querySelectorAll?.("a[href]") || []).filter((a) => {
      const href = a.getAttribute?.("href") || "";
      return !/\/feed\//i.test(href) && Boolean(cleanText(a.textContent));
    });
    if (links.length > 0) {
      for (const a of links) {
        const resolved = resolveUrl(a.getAttribute?.("href"), baseUrl) || "";
        addSampleSet(a.textContent, { producer: sampleProducer, officialUrl: resolved });
      }
    } else {
      addSampleSet(metaSetEl.textContent, { producer: sampleProducer, officialUrl: "" });
    }
  }
  if (result.sample_sets.length === 0) {
    const sampleSetEls = queryAllUnique(metaRoot, SELECTORS.recording.sampleSets);
    for (const el of sampleSetEls) {
      const href = el.getAttribute?.("href") || "";
      if (/\/feed\//i.test(href)) continue;
      const resolved = href ? resolveUrl(href, baseUrl) || "" : "";
      addSampleSet(el.textContent, { producer: sampleProducer, officialUrl: resolved });
    }
  }

  // VPO software & version (e.g. "Hauptwerk VIII" -> name "Hauptwerk", version "VIII")
  const vpoEl =
    queryFirst(metaRoot, SELECTORS.recording.vpoSoftware) ||
    getMetadataElement(metaMap, ["vpo software", "software", "virtual organ", "played on"]);
  if (vpoEl) {
    const split = splitSoftwareNameAndVersion(vpoEl.textContent);
    result.vpo_software_name = split.name;
    result.vpo_software_version = split.version;
  }

  // Period / Genre
  const genreEl =
    queryFirst(metaRoot, SELECTORS.recording.periodGenre) ||
    getMetadataElement(metaMap, ["genre", "period", "period / genre", "period/genre", "style", "era"]);
  if (genreEl) {
    result.period_genre_name = cleanText(genreEl.textContent);
  }

  // Acoustics ("surround" if Recorded in mentions Surround, else normalized choice or "")
  const acousticsEl =
    queryFirst(metaRoot, SELECTORS.recording.acoustics) ||
    getMetadataElement(metaMap, ["acoustics", "reverb", "sample type", "perspective", "recorded in"]);
  if (acousticsEl) {
    result.acoustics = normalizeAcoustics(acousticsEl.textContent);
  }

  // Live performance
  const liveEl =
    queryFirst(metaRoot, SELECTORS.recording.livePerformance) ||
    getMetadataElement(metaMap, ["performance", "live", "live performance", "performance type", "recording type"]);
  if (liveEl) {
    const liveVal = cleanText(
      liveEl.getAttribute?.("data-live") || liveEl.textContent
    ).toLowerCase();
    const explicitlyNotLive = /\b(?:not\s+live|non[- ]?live|midi|sequenced|false|no)\b/.test(liveVal);
    if (
      !explicitlyNotLive &&
      (/^(?:true|yes|1|live|live performance|real organ|pipe organ)$/.test(liveVal) ||
        /\blive\b/.test(liveVal))
    ) {
      result.is_live_performance = true;
    }
  }

  // Registration notes
  const regEl =
    queryFirst(metaRoot, SELECTORS.recording.registrationNotes) ||
    getMetadataElement(metaMap, ["registration", "registration notes", "stops", "stop list"]);
  if (regEl) {
    result.registration_notes = extractMultilineText(regEl);
  }

  // Description (preserving <br> line breaks as \n)
  const descEl =
    queryFirst(metaRoot, SELECTORS.recording.description) ||
    getMetadataElement(metaMap, ["description", "notes", "program notes", "comment", "comments"]);
  if (descEl) {
    result.description = extractMultilineText(descEl);
  }

  // Tags
  const tagSeen = new Set();
  const tagEls = queryAllUnique(metaRoot, SELECTORS.recording.tags);
  for (const tagEl of tagEls) {
    const tag = cleanText(tagEl.textContent).replace(/^#/, "");
    if (tag && !tagSeen.has(tag.toLowerCase())) {
      tagSeen.add(tag.toLowerCase());
      result.tags.push(tag);
    }
  }
  if (result.tags.length === 0) {
    const metaTagsEl = getMetadataElement(metaMap, ["tags", "keywords", "category"]);
    if (metaTagsEl) {
      for (const part of cleanText(metaTagsEl.textContent).split(/[,;]+/)) {
        const tag = cleanText(part).replace(/^#/, "");
        if (tag && !tagSeen.has(tag.toLowerCase())) {
          tagSeen.add(tag.toLowerCase());
          result.tags.push(tag);
        }
      }
    }
  }

  // Score URL
  const scoreEl =
    queryFirst(metaRoot, SELECTORS.recording.scoreLinks) ||
    getMetadataElement(metaMap, ["score", "sheet music", "imslp"])?.querySelector?.("a[href]");
  if (scoreEl) {
    const scoreUrl = resolveUrl(scoreEl.getAttribute?.("href"), baseUrl);
    if (scoreUrl) result.score_url = scoreUrl;
  }

  // YouTube URL
  const ytEl =
    queryFirst(metaRoot, SELECTORS.recording.youtubeLinks) ||
    getMetadataElement(metaMap, ["youtube", "video"])?.querySelector?.("a[href], iframe[src]");
  if (ytEl) {
    const rawYt = ytEl.getAttribute?.("href") || ytEl.getAttribute?.("src");
    const normalizedYt = normalizeYouTubeUrl(rawYt, baseUrl);
    if (normalizedYt) result.youtube_url = normalizedYt;
  }

  // Original published date (explicit date fields first, then parenthesized date in Uploaded by:)
  const dateEl =
    queryFirst(metaRoot, SELECTORS.recording.publishedDate) ||
    doc.querySelector('meta[property="article:published_time"]') ||
    getMetadataElement(metaMap, ["upload date", "date uploaded", "published", "published on", "date", "added"]);
  if (dateEl) {
    const rawDate =
      dateEl.getAttribute?.("datetime") ||
      dateEl.getAttribute?.("content") ||
      cleanText(dateEl.textContent);
    result.original_published_at = normalizeLegacyDate(rawDate);
    if (!result.original_published_at && rawDate) {
      const parenMatch = rawDate.match(/\(([^()]+)\)/);
      if (parenMatch) {
        result.original_published_at = normalizeLegacyDate(parenMatch[1]);
      }
    }
  }
  if (!result.original_published_at && uploadedByEl) {
    const uploadedText = cleanText(uploadedByEl.textContent);
    const parenMatches = uploadedText.matchAll(/\(([^()]+)\)/g);
    for (const m of parenMatches) {
      const parsedDate = normalizeLegacyDate(m[1]);
      if (parsedDate) {
        result.original_published_at = parsedDate;
        break;
      }
    }
  }

  // Audio URL & filename (<audio src>, #download_piece, or zAudio inline script)
  // Ignore CometChat notification audio elements whose src contains `/cometchat/`.
  const audioCandidates = queryAllUnique(doc, SELECTORS.recording.audioElements);
  for (const audioEl of audioCandidates) {
    const rawAudio =
      audioEl.getAttribute?.("data-audio-url") ||
      audioEl.getAttribute?.("data-mp3") ||
      audioEl.getAttribute?.("src") ||
      audioEl.getAttribute?.("href");
    if (!rawAudio || isIgnoredAudioUrl(rawAudio)) continue;
    const resolvedAudio = resolveUrl(rawAudio, baseUrl);
    if (!resolvedAudio || isIgnoredAudioUrl(resolvedAudio)) continue;

    result.audio_url = resolvedAudio;
    const dlAttr = cleanText(audioEl.getAttribute?.("download"));
    const fallbackName = `cb_${result.external_source_id || "recording"}.mp3`;
    result.audio_filename = dlAttr || extractFilenameFromUrl(resolvedAudio, fallbackName);
    break;
  }
  if (!result.audio_url && scriptVars.zaudio_url && !isIgnoredAudioUrl(scriptVars.zaudio_url)) {
    const resolvedAudio = resolveUrl(scriptVars.zaudio_url, baseUrl);
    if (resolvedAudio && !isIgnoredAudioUrl(resolvedAudio)) {
      result.audio_url = resolvedAudio;
      const fallbackName = `cb_${result.external_source_id || "recording"}.mp3`;
      result.audio_filename = extractFilenameFromUrl(resolvedAudio, fallbackName);
    }
  }

  // MIDI URL & filename
  const midiEl = queryFirst(doc, SELECTORS.recording.midiElements);
  if (midiEl) {
    const rawMidi =
      midiEl.getAttribute?.("data-midi-url") ||
      midiEl.getAttribute?.("href") ||
      midiEl.getAttribute?.("src");
    const resolvedMidi = resolveUrl(rawMidi, baseUrl);
    if (resolvedMidi) {
      result.midi_url = resolvedMidi;
      const dlAttr = cleanText(midiEl.getAttribute?.("download"));
      const fallbackMidi = `cb_${result.external_source_id || "recording"}.mid`;
      result.midi_filename = dlAttr || extractFilenameFromUrl(resolvedMidi, fallbackMidi);
    }
  }

  return result;
}

export default {
  DEFAULT_BASE_URL,
  SELECTORS,
  cleanText,
  resolveUrl,
  normalizeLegacyDate,
  extractRecordingIdFromUrl,
  extractPlaylistIdFromUrl,
  parseLoggedInUser,
  parseProfileAndSampleSets,
  parseUploadsList,
  parsePlaylistsList,
  parsePlaylistDetail,
  parseRecordingDetail,
};
