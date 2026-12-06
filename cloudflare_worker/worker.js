const ROOM_CODE_RE = /^GEORG-[A-Z0-9]{4}$/i;
const MAX_ROOM_CAPACITY = 10;
const MIN_ROOM_CAPACITY = 3;
const MAX_MESSAGE_BYTES = 16 * 1024;
const MESSAGE_WINDOW_MS = 10_000;
const MAX_MESSAGES_PER_WINDOW = 30;

function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "content-type": "application/json; charset=utf-8",
      "cache-control": "no-store",
      "access-control-allow-origin": "*",
      "access-control-allow-methods": "GET, OPTIONS",
      "access-control-allow-headers": "content-type",
    },
  });
}

function isIpAddress(value) {
  const candidate = value.trim();
  if (/^(?:\d{1,3}\.){3}\d{1,3}$/.test(candidate)) {
    return candidate.split(".").every((part) => Number(part) <= 255);
  }
  if (!candidate.includes(":") || !/^[\da-f:.]+$/i.test(candidate)) return false;
  try {
    return new URL(`http://[${candidate}]/`).hostname.length > 0;
  } catch {
    return false;
  }
}

function publicHostName(value) {
  const name = typeof value === "string"
    ? value.replace(/[\u0000-\u001f\u007f]/g, "").trim().slice(0, 32)
    : "";
  if (
    !name
    || isIpAddress(name)
    || /^\d{1,3}(?:\.\d{1,3}){3}:\d{1,5}$/.test(name)
  ) {
    return "Игрок";
  }
  return name;
}

const IP_FIELD_NAMES = new Set([
  "ip",
  "ipaddress",
  "clientip",
  "remoteip",
  "clientipaddress",
  "remoteipaddress",
  "clientaddress",
  "remoteaddress",
]);

function sanitizeMessage(value, depth = 0) {
  if (depth > 20) throw new Error("Message nesting is too deep");
  if (typeof value === "string") return isIpAddress(value) ? "[redacted]" : value;
  if (Array.isArray(value)) return value.map((item) => sanitizeMessage(item, depth + 1));
  if (value && typeof value === "object") {
    const clean = Object.create(null);
    for (const [key, item] of Object.entries(value)) {
      if (IP_FIELD_NAMES.has(key.toLowerCase().replace(/[^a-z0-9]/g, ""))) continue;
      clean[key] = sanitizeMessage(item, depth + 1);
    }
    return clean;
  }
  return value;
}

function messageText(data) {
  if (typeof data === "string") return data;
  if (data instanceof ArrayBuffer) return new TextDecoder().decode(data);
  if (ArrayBuffer.isView(data)) {
    return new TextDecoder().decode(new Uint8Array(data.buffer, data.byteOffset, data.byteLength));
  }
  return null;
}

function getRoomCapacity(value) {
  if (!/^\d+$/.test(value || "")) return null;
  const capacity = Number(value);
  return Number.isInteger(capacity) && capacity >= MIN_ROOM_CAPACITY && capacity <= MAX_ROOM_CAPACITY
    ? capacity
    : null;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    if (request.method === "OPTIONS") {
      return new Response(null, {
        status: 204,
        headers: {
          "access-control-allow-origin": "*",
          "access-control-allow-methods": "GET, OPTIONS",
          "access-control-allow-headers": "content-type",
          "access-control-max-age": "86400",
        },
      });
    }

    if (url.pathname === "/health" && request.method === "GET") {
      return jsonResponse({ ok: true });
    }

    if (url.pathname === "/rooms" && request.method === "GET") {
      const registryId = env.PUBLIC_LOBBY.idFromName("public-lobby");
      return env.PUBLIC_LOBBY.get(registryId).fetch("https://public-lobby/rooms");
    }

    const roomMatch = url.pathname.match(/^\/room\/([^/]+)$/);
    if (!roomMatch) return jsonResponse({ error: "not_found" }, 404);

    const roomCode = roomMatch[1].toUpperCase();
    if (!ROOM_CODE_RE.test(roomCode)) {
      return jsonResponse({ error: "invalid_room_code" }, 400);
    }
    const createParam = url.searchParams.get("create");
    if (createParam !== null && createParam !== "1" && createParam !== "0") {
      return jsonResponse({ error: "invalid_create_flag" }, 400);
    }
    if (request.method !== "GET" || request.headers.get("Upgrade")?.toLowerCase() !== "websocket") {
      return jsonResponse({ error: "websocket_upgrade_required" }, 426);
    }

    const roomId = env.ROOMS.idFromName(roomCode);
    return env.ROOMS.get(roomId).fetch(request);
  },
};

export class GameRoom {
  constructor(state, env) {
    this.state = state;
    this.env = env;
    this.sql = state.storage.sql;
    this.sql.exec(
      "CREATE TABLE IF NOT EXISTS rooms (room_code TEXT PRIMARY KEY, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)",
    );
    const columns = new Set(this.sql.exec("PRAGMA table_info(rooms)").toArray().map((column) => column.name));
    if (!columns.has("capacity")) {
      this.sql.exec("ALTER TABLE rooms ADD COLUMN capacity INTEGER NOT NULL DEFAULT 10");
    }
    if (!columns.has("host_id")) {
      this.sql.exec("ALTER TABLE rooms ADD COLUMN host_id TEXT");
    }
    if (!columns.has("closed")) {
      this.sql.exec("ALTER TABLE rooms ADD COLUMN closed INTEGER NOT NULL DEFAULT 0");
    }
    if (!columns.has("public_room")) {
      this.sql.exec("ALTER TABLE rooms ADD COLUMN public_room INTEGER NOT NULL DEFAULT 0");
    }
    if (!columns.has("host_name")) {
      this.sql.exec("ALTER TABLE rooms ADD COLUMN host_name TEXT NOT NULL DEFAULT 'Игрок'");
    }
    this.lastDirectoryUpdate = 0;
  }

  openSockets() {
    return this.state.getWebSockets().filter((socket) => socket.readyState === 1);
  }

  roomRecord(roomCode) {
    return this.sql.exec(
      "SELECT room_code, capacity, host_id, closed, public_room, host_name FROM rooms WHERE room_code = ?",
      roomCode,
    ).toArray()[0] || null;
  }

  async updatePublicDirectory(room, players, remove = false) {
    if (!room || !room.public_room) return;
    if (room.closed && !remove) remove = true;
    const registryId = this.env.PUBLIC_LOBBY.idFromName("public-lobby");
    const registry = this.env.PUBLIC_LOBBY.get(registryId);
    const path = remove ? "/remove" : "/register";
    const response = await registry.fetch(`https://public-lobby${path}`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        code: room.room_code,
        host_name: room.host_name || "Игрок",
        players: Math.max(0, players),
        capacity: room.capacity,
      }),
    });
    if (!response.ok) {
      console.error(`Public lobby registry update failed: HTTP ${response.status}`);
    }
  }

  async fetch(request) {
    const url = new URL(request.url);
    const match = url.pathname.match(/^\/room\/(GEORG-[A-Z0-9]{4})$/i);
    if (
      request.method !== "GET" ||
      request.headers.get("Upgrade")?.toLowerCase() !== "websocket" ||
      !match
    ) {
      return jsonResponse({ error: "invalid_websocket_request" }, 400);
    }

    const roomCode = match[1].toUpperCase();
    const create = url.searchParams.get("create") === "1";
    const publicFlag = url.searchParams.get("public");
    if (publicFlag !== null && publicFlag !== "0" && publicFlag !== "1") {
      return jsonResponse({ error: "invalid_public_flag" }, 400);
    }
    const isPublic = create && publicFlag === "1";
    const hostName = publicHostName(url.searchParams.get("host_name"));
    let room = this.roomRecord(roomCode);
    if (room && this.openSockets().length === 0) {
      await this.updatePublicDirectory(room, 0, true);
      this.sql.exec("DELETE FROM rooms WHERE room_code = ?", roomCode);
      room = null;
    }
    let capacity;

    if (create) {
      capacity = getRoomCapacity(url.searchParams.get("capacity"));
      if (capacity === null) return jsonResponse({ error: "invalid_capacity", min: MIN_ROOM_CAPACITY, max: MAX_ROOM_CAPACITY }, 400);
      if (room || this.openSockets().length > 0) {
        return jsonResponse({ error: "room_already_exists" }, 409);
      }
      const now = Date.now();
      this.sql.exec(
        "INSERT INTO rooms (room_code, created_at, updated_at, capacity, host_id, closed, public_room, host_name) VALUES (?, ?, ?, ?, NULL, 0, ?, ?)",
        roomCode,
        now,
        now,
        capacity,
        isPublic ? 1 : 0,
        hostName,
      );
      room = this.roomRecord(roomCode);
    } else {
      if (!room) return jsonResponse({ error: "room_not_found" }, 404);
      if (room.closed) return jsonResponse({ error: "room_closed" }, 410);
      capacity = room.capacity;
      this.sql.exec("UPDATE rooms SET updated_at = ? WHERE room_code = ?", Date.now(), roomCode);
    }

    const currentSockets = this.openSockets();
    if (currentSockets.length >= capacity) {
      return jsonResponse({ error: "room_full", capacity }, 409);
    }

    const isHost = create;
    const now = Date.now();
    const pair = new WebSocketPair();
    const client = pair[0];
    const server = pair[1];
    this.state.acceptWebSocket(server);
    server.serializeAttachment({
      roomCode,
      host: isHost,
      pid: null,
      windowStarted: now,
      messageCount: 0,
    });

    const playerCount = this.openSockets().length;
    const currentRoom = this.roomRecord(roomCode);
    await this.updatePublicDirectory(currentRoom, playerCount);
    server.send(JSON.stringify(this.roomState(server, currentRoom, playerCount)));
    this.broadcast({ type: "player_count", players: playerCount, capacity }, server);

    return new Response(null, { status: 101, webSocket: client });
  }

  roomState(socket, room, players) {
    const attachment = socket.deserializeAttachment() || {};
    return {
      type: "room_state",
      players,
      capacity: room?.capacity ?? MAX_ROOM_CAPACITY,
      host: Boolean(attachment.host),
      host_pid: room?.host_id ?? null,
      pid: attachment.pid ?? null,
    };
  }

  sendRoomStates(roomCode) {
    const room = this.roomRecord(roomCode);
    if (!room) return;
    const sockets = this.openSockets();
    for (const socket of sockets) {
      try {
        socket.send(JSON.stringify(this.roomState(socket, room, sockets.length)));
      } catch {
        socket.close(1011, "Relay failed");
      }
    }
  }

  async webSocketMessage(socket, data) {
    const text = messageText(data);
    if (text === null || new TextEncoder().encode(text).byteLength > MAX_MESSAGE_BYTES) {
      socket.close(1009, "Message too large or unsupported");
      return;
    }

    let attachment = socket.deserializeAttachment() || {};
    const now = Date.now();
    if (!Number.isFinite(attachment.windowStarted) || now - attachment.windowStarted >= MESSAGE_WINDOW_MS) {
      attachment = { ...attachment, windowStarted: now, messageCount: 0 };
    }
    attachment.messageCount = (attachment.messageCount || 0) + 1;
    socket.serializeAttachment(attachment);
    if (attachment.messageCount > MAX_MESSAGES_PER_WINDOW) {
      socket.send(JSON.stringify({ type: "error", error: "rate_limited" }));
      socket.close(1008, "Rate limit exceeded");
      return;
    }

    let payload;
    try {
      payload = sanitizeMessage(JSON.parse(text));
    } catch {
      socket.send(JSON.stringify({ type: "error", error: "invalid_json" }));
      return;
    }

    const serialized = JSON.stringify(payload);
    if (new TextEncoder().encode(serialized).byteLength > MAX_MESSAGE_BYTES) {
      socket.close(1009, "Message too large");
      return;
    }

    if (payload && typeof payload === "object" && !Array.isArray(payload) && payload.type === "hello") {
      const pid = typeof payload.pid === "string" ? payload.pid.trim() : "";
      if (pid && pid.length <= 64 && !/[\u0000-\u001f\u007f]/.test(pid)) {
        const duplicate = this.openSockets().some((other) => {
          if (other === socket) return false;
          return (other.deserializeAttachment() || {}).pid === pid;
        });
        if (duplicate) {
          socket.send(JSON.stringify({ type: "error", error: "duplicate_pid" }));
          return;
        }

        if (!attachment.pid || attachment.pid === pid) {
          attachment.pid = pid;
          socket.serializeAttachment(attachment);
          if (attachment.host) {
            const name = typeof payload.name === "string"
              ? payload.name.replace(/[\u0000-\u001f\u007f]/g, "").trim().slice(0, 32)
              : "";
            this.sql.exec(
              "UPDATE rooms SET host_id = ?, host_name = CASE WHEN ? <> '' THEN ? ELSE host_name END, updated_at = ? WHERE room_code = ? AND closed = 0",
              pid,
              name,
              name,
              Date.now(),
              attachment.roomCode,
            );
          }
          this.sendRoomStates(attachment.roomCode);
        }
      }
    }

    const roomCode = attachment.roomCode;
    const room = roomCode ? this.roomRecord(roomCode) : null;
    if (
      room?.public_room
      && (payload?.type === "hello" || now - this.lastDirectoryUpdate >= 10_000)
    ) {
      this.lastDirectoryUpdate = now;
      await this.updatePublicDirectory(room, this.openSockets().length);
    }
    this.broadcast(payload, socket);
  }

  async webSocketClose(socket) {
    await this.handleSocketEnd(socket);
  }

  async webSocketError(socket) {
    await this.handleSocketEnd(socket);
  }

  async handleSocketEnd(socket) {
    const attachment = socket.deserializeAttachment() || {};
    const roomCode = attachment.roomCode;
    if (!roomCode) return;

    const room = this.roomRecord(roomCode);
    if (attachment.host && room && !room.closed) {
      this.sql.exec("UPDATE rooms SET closed = 1, updated_at = ? WHERE room_code = ?", Date.now(), roomCode);
      await this.updatePublicDirectory(room, 0, true);
      this.broadcast({ type: "player_count", players: this.openSockets().length, capacity: room.capacity });
      this.broadcast({ type: "room_closed", reason: "host_left" });
      for (const other of this.openSockets()) other.close(1001, "Room host disconnected");
    }

    const remaining = this.openSockets();
    if (remaining.length === 0) {
      this.sql.exec("DELETE FROM rooms WHERE room_code = ?", roomCode);
      await this.updatePublicDirectory(room, 0, true);
    } else if (!attachment.host) {
      const currentRoom = this.roomRecord(roomCode);
      await this.updatePublicDirectory(room, remaining.length);
      this.broadcast({
        type: "player_count",
        players: remaining.length,
        capacity: currentRoom?.capacity ?? MAX_ROOM_CAPACITY,
      });
    }
  }

  broadcast(payload, excludedSocket) {
    const serialized = JSON.stringify(payload);
    for (const socket of this.openSockets()) {
      if (socket === excludedSocket) continue;
      try {
        socket.send(serialized);
      } catch {
        socket.close(1011, "Relay failed");
      }
    }
  }
}

export class PublicLobby {
  constructor(state) {
    this.sql = state.storage.sql;
    this.sql.exec(
      "CREATE TABLE IF NOT EXISTS public_rooms (room_code TEXT PRIMARY KEY, host_name TEXT NOT NULL, players INTEGER NOT NULL, capacity INTEGER NOT NULL, updated_at INTEGER NOT NULL)",
    );
  }

  async fetch(request) {
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/rooms") {
      const cutoff = Date.now() - 45_000;
      this.sql.exec("DELETE FROM public_rooms WHERE updated_at < ?", cutoff);
      const rooms = this.sql.exec(
        "SELECT room_code AS code, host_name, players, capacity FROM public_rooms WHERE updated_at >= ? AND players > 0 ORDER BY updated_at DESC LIMIT 100",
        cutoff,
      ).toArray();
      return jsonResponse({ rooms });
    }

    if (request.method !== "POST" || !["/register", "/remove"].includes(url.pathname)) {
      return jsonResponse({ error: "not_found" }, 404);
    }

    let payload;
    try {
      payload = await request.json();
    } catch {
      return jsonResponse({ error: "invalid_json" }, 400);
    }
    if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
      return jsonResponse({ error: "invalid_json" }, 400);
    }
    const code = typeof payload?.code === "string" ? payload.code.toUpperCase() : "";
    if (!ROOM_CODE_RE.test(code)) return jsonResponse({ error: "invalid_room_code" }, 400);
    if (url.pathname === "/remove") {
      this.sql.exec("DELETE FROM public_rooms WHERE room_code = ?", code);
      return jsonResponse({ ok: true });
    }

    const capacity = Number(payload.capacity);
    const players = Number(payload.players);
    if (
      !Number.isInteger(capacity) || capacity < MIN_ROOM_CAPACITY || capacity > MAX_ROOM_CAPACITY
      || !Number.isInteger(players) || players < 1 || players > capacity
    ) {
      return jsonResponse({ error: "invalid_room_state" }, 400);
    }
    const hostName = publicHostName(payload.host_name);
    this.sql.exec("DELETE FROM public_rooms WHERE room_code = ?", code);
    this.sql.exec(
      "INSERT INTO public_rooms (room_code, host_name, players, capacity, updated_at) VALUES (?, ?, ?, ?, ?)",
      code,
      hostName,
      players,
      capacity,
      Date.now(),
    );
    return jsonResponse({ ok: true });
  }
}
