--------------------------------------------------------------------------------
-- Snipper: double-tap RIGHT COMMAND -> screenshot -> local LLM -> answer overlay.
--   double-tap right ⌘             fast answer (no thinking, ~5-8 s)
--   hold ⇧ + double-tap right ⌘    thinking mode (slower, more accurate)
--   double-tap while running       cancel
--   Esc / click overlay            close
-- Loaded from ~/.hammerspoon/init.lua via require("snipper").
--------------------------------------------------------------------------------
local M = {}

local DIR = debug.getinfo(1, "S").source:sub(2):match("(.*/)")
local SCRIPT = DIR .. "snipper.py"
local PYTHON = hs.fs.attributes("/opt/homebrew/bin/python3") and "/opt/homebrew/bin/python3" or "/usr/bin/python3"

local CFG = {
  keyCode   = 54,    -- right command (left cmd = 55, right option = 61, left option = 58)
  flag      = "cmd", -- modifier flag of that key: "cmd" or "alt"
  tapMax    = 0.25,  -- max seconds the key may be held for it to count as a tap
  gapMax    = 0.35,  -- max seconds between the two taps
  width     = 500,
  margin    = 18,
  maxHeightFrac = 0.7,
}

local SHIFT_CODES = { [56] = true, [60] = true }

M.state = {}

-- Debug log: snipper-ocr/snipper.log
local LOG = DIR .. "snipper.log"
local function log(...)
  local f = io.open(LOG, "a")
  if f then f:write(os.date("%H:%M:%S "), table.concat({...}, " "), "\n"); f:close() end
end
M.log = log
M.task, M.wv, M.screen, M.tmpfile = nil, nil, nil, nil

--------------------------------------------------------------------------------
-- Overlay
--------------------------------------------------------------------------------
local HTML = [[
<!doctype html><html><head><meta charset="utf-8"><style>
  :root { color-scheme: dark; }
  html,body { margin:0; background:transparent; overflow:hidden; }
  #card { margin:10px; padding:14px 16px 10px; border-radius:14px;
    background:rgba(24,24,28,.92); color:#ececf1; border:1px solid rgba(255,255,255,.12);
    box-shadow:0 10px 30px rgba(0,0,0,.45); backdrop-filter:blur(20px);
    font:13.5px/1.5 -apple-system,BlinkMacSystemFont,sans-serif; cursor:default;
    max-height:calc(100vh - 20px); overflow-y:auto; box-sizing:border-box; }
  #hdr { display:flex; align-items:center; gap:8px; font-size:11.5px; color:#9a9aa6; margin-bottom:6px; }
  #hdr .dot { width:7px; height:7px; border-radius:50%; background:#5b9cff; flex:none; }
  #hdr.busy .dot { animation:pulse 1s infinite ease-in-out; }
  #hdr.think .dot { background:#c08bff; }
  #hdr.err .dot { background:#ff6b6b; }
  #hdr .x { margin-left:auto; opacity:.6; }
  @keyframes pulse { 50% { opacity:.25; transform:scale(.7);} }
  #ans p { margin:0 0 8px; } #ans strong { color:#fff; }
  #ans code { background:rgba(255,255,255,.1); padding:1px 4px; border-radius:4px; font:12px ui-monospace,Menlo,monospace; }
  #ans pre { background:rgba(255,255,255,.07); padding:8px; border-radius:8px; overflow-x:auto; }
  #ans pre code { background:none; padding:0; }
  #ans ul,#ans ol { margin:0 0 8px; padding-left:20px; }
  #ans h1,#ans h2,#ans h3 { font-size:14px; margin:6px 0; }
  #err { color:#ff8f8f; white-space:pre-wrap; }
  #foot { font-size:10.5px; color:#6f6f7a; margin-top:4px; }
</style></head><body>
<div id="card" onclick="post({type:'close'})">
  <div id="hdr" class="busy"><span class="dot"></span><span id="status">Starting…</span><span class="x">esc ✕</span></div>
  <div id="ans"></div><div id="err"></div><div id="foot"></div>
</div>
<script>
function post(m){ try{ webkit.messageHandlers.snipper.postMessage(m) }catch(e){} }
function esc(s){ return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }
function inline(s){
  return s.replace(/`([^`]+)`/g,'<code>$1</code>')
          .replace(/\*\*([^*]+)\*\*/g,'<strong>$1</strong>')
          .replace(/(^|[^*])\*([^*\n]+)\*/g,'$1<em>$2</em>');
}
function md(src){
  var out=[], parts=esc(src).split(/```/);
  parts.forEach(function(p,i){
    if(i%2){ out.push('<pre><code>'+p.replace(/^[\w+-]*\n/,'')+'</code></pre>'); return; }
    p.split(/\n{2,}/).forEach(function(b){
      if(!b.trim()) return;
      var lines=b.split('\n');
      if(lines.every(function(l){return /^\s*([-*•]|\d+[.)])\s+/.test(l)||!l.trim();})){
        var ol=/^\s*\d/.test(lines[0]);
        out.push((ol?'<ol>':'<ul>')+lines.filter(function(l){return l.trim()}).map(function(l){
          return '<li>'+inline(l.replace(/^\s*([-*•]|\d+[.)])\s+/,''))+'</li>'}).join('')+(ol?'</ol>':'</ul>'));
      } else if(/^#{1,3}\s/.test(b)) out.push('<h3>'+inline(b.replace(/^#+\s*/,''))+'</h3>');
      else out.push('<p>'+inline(b).replace(/\n/g,'<br>')+'</p>');
    });
  });
  return out.join('');
}
var card=document.getElementById('card');
function render(s){
  var h=document.getElementById('hdr');
  h.className=(s.busy?'busy ':'')+(s.think?'think ':'')+(s.error?'err':'');
  document.getElementById('status').textContent=s.status||'';
  document.getElementById('ans').innerHTML=md(s.answer||'');
  document.getElementById('err').textContent=s.error||'';
  document.getElementById('foot').textContent=s.footer||'';
  post({type:'height', h:card.scrollHeight+20});
  card.scrollTop=card.scrollHeight;
}
window.onload=function(){ post({type:'ready'}); };
</script></body></html>
]]

local function overlayFrame(h)
  local f = (M.screen or hs.screen.mainScreen()):frame()
  h = math.min(math.max(h or 90, 70), f.h * CFG.maxHeightFrac)
  return hs.geometry.rect(f.x + f.w - CFG.width - CFG.margin, f.y + f.h - h - CFG.margin, CFG.width, h)
end

local renderPending = false
function M.render()
  if not M.wv or renderPending then return end
  renderPending = true
  hs.timer.doAfter(0.05, function()  -- throttle: at most ~20 redraws/s while streaming
    renderPending = false
    if M.wv then M.wv:evaluateJavaScript("window.render && render(" .. hs.json.encode(M.state) .. ")") end
  end)
end

function M.hideOverlay()
  if M.escKey then M.escKey:disable() end
  if M.wv then M.wv:delete(); M.wv = nil end
end

function M.showOverlay()
  M.hideOverlay()
  local uc = hs.webview.usercontent.new("snipper")
  uc:setCallback(function(msg)
    local b = msg.body or {}
    if b.type == "close" then M.hideOverlay()
    elseif b.type == "ready" then M.render()
    elseif b.type == "height" and M.wv then M.wv:frame(overlayFrame(b.h)) end
  end)
  M.wv = hs.webview.new(overlayFrame(90), { javaScriptEnabled = true }, uc)
    :windowStyle({ "borderless", "nonactivating" })
    :level(hs.drawing.windowLevels.overlay)
    :behaviorAsLabels({ "canJoinAllSpaces", "stationary", "fullScreenAuxiliary" })
    :transparent(true)
    :allowTextEntry(false)
    :shadow(false)
    :html(HTML)
    :show()
  M.escKey = M.escKey or hs.hotkey.new({}, "escape", function() M.cancel(); M.hideOverlay() end)
  M.escKey:enable()
end

--------------------------------------------------------------------------------
-- Pipeline
--------------------------------------------------------------------------------
local function cleanup()
  if M.tmpfile then os.remove(M.tmpfile); M.tmpfile = nil end
end

function M.cancel()
  if M.task and M.task:isRunning() then M.task:terminate() end
  M.task = nil
  cleanup()
end

local function handleLine(line)
  local ok, msg = pcall(hs.json.decode, line)
  if not ok or type(msg) ~= "table" then return end
  if msg.t == "status" then M.state.status = msg.v
  elseif msg.t == "delta" then M.state.answer = (M.state.answer or "") .. msg.v
  elseif msg.t == "done" then M.state.busy = false; M.state.status = "Done"; M.state.footer = msg.v
  elseif msg.t == "error" then M.state.busy = false; M.state.status = "Error"; M.state.error = msg.v
  end
  M.render()
end

function M.trigger(think)
  log("TRIGGER think=" .. tostring(think))
  if M.task and M.task:isRunning() then  -- double-tap while running = cancel
    M.cancel()
    M.state.busy, M.state.status = false, "Cancelled"
    M.render()
    return
  end
  M.hideOverlay()  -- never capture our own overlay
  M.screen = hs.mouse.getCurrentScreen() or hs.screen.mainScreen()

  hs.timer.doAfter(0.06, function()
    M.state = { busy = true, think = think, status = think and "Capturing (thinking mode)…" or "Capturing…",
                answer = "", footer = "", error = nil }
    local img = M.screen:snapshot()
    M.showOverlay()
    if not img then
      M.state.busy, M.state.status = false, "Error"
      M.state.error = "Screenshot failed. Give Hammerspoon Screen Recording permission:\n" ..
                      "System Settings → Privacy & Security → Screen & System Audio Recording, then reload."
      M.render()
      return
    end
    M.tmpfile = os.tmpname() .. ".png"
    img:saveToFile(M.tmpfile)

    local buf = ""
    local args = { SCRIPT, M.tmpfile }
    if think then table.insert(args, "--think") end
    M.task = hs.task.new(PYTHON,
      function(code, out, err)  -- exit callback: flush leftovers
        if buf ~= "" then handleLine(buf); buf = "" end
        if code ~= 0 and not M.state.error and M.state.busy then
          M.state.busy, M.state.status = false, "Error"
          M.state.error = (err and err ~= "") and err:sub(-500) or ("exited with code " .. tostring(code))
          M.render()
        end
        M.task = nil
        cleanup()
      end,
      function(_, out, _)  -- streaming callback
        buf = buf .. (out or "")
        while true do
          local nl = buf:find("\n", 1, true)
          if not nl then break end
          handleLine(buf:sub(1, nl - 1))
          buf = buf:sub(nl + 1)
        end
        return true
      end,
      args)
    M.task:start()
  end)
end

--------------------------------------------------------------------------------
-- Double-tap detector for right command
--------------------------------------------------------------------------------
local downAt, lastTapAt, interrupted, shiftHeld = nil, 0, false, false
local now = hs.timer.secondsSinceEpoch
local T = hs.eventtap.event.types

M.tap = hs.eventtap.new({ T.flagsChanged, T.keyDown, T.leftMouseDown }, function(e)
  local t = e:getType()
  if t ~= T.flagsChanged then  -- any other input between taps breaks the sequence
    interrupted, lastTapAt = true, 0
    return false
  end
  local code, flags = e:getKeyCode(), e:getFlags()
  if code == CFG.keyCode then
    if flags[CFG.flag] then  -- pressed
      local other
      if CFG.flag == "cmd" then other = flags.alt else other = flags.cmd end
      downAt, interrupted = now(), (other or flags.ctrl or flags.fn) and true or false
      shiftHeld = flags.shift or false
    else               -- released
      local n = now()
      if downAt and not interrupted and n - downAt < CFG.tapMax then
        if n - lastTapAt < CFG.gapMax then
          lastTapAt = 0
          local think = shiftHeld
          hs.timer.doAfter(0, function() M.trigger(think) end)
        else
          lastTapAt = n
        end
      else
        lastTapAt = 0
      end
      downAt = nil
    end
  elseif not SHIFT_CODES[code] then  -- another modifier involved (shift is allowed)
    interrupted, lastTapAt = true, 0
  end
  return false
end)
M.tap:start()

-- macOS sometimes disables event taps (e.g. after a slow callback); keep it alive.
M.watchdog = hs.timer.doEvery(5, function()
  if not M.tap:isEnabled() then M.tap:start() end
end)

if not hs.screenRecordingState() then hs.screenRecordingState(true) end  -- prompts for permission once

log("loaded; accessibility=" .. tostring(hs.accessibilityState()) .. " screenRecording=" .. tostring(hs.screenRecordingState())
    .. " tapEnabled=" .. tostring(M.tap:isEnabled()) .. " python=" .. PYTHON)

return M
