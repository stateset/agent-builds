-- Buildr Coding & Cloud Rust Build Swarms integration for Rex
-- Source this file from ~/.config/rex/init.lua:
--   dofile("/home/dom/agent-builds/docs/rex-swarms.lua")
-- Or regenerate with a custom path via:
--   buildr swarm rex init-lua

local BUILDR = os.getenv("BUILDR_BIN") or "/home/dom/.local/bin/buildr"

rex.action({
  name = "buildr_swarms_dashboard",
  title = "Buildr: Open Cloud Swarms Dashboard",
  run = function(ctx)
    local cwd = (ctx and ctx.cwd) or "."
    return rex.call("session.new_window", {
      session_id = ctx and ctx.session_id or nil,
      label = "Buildr Swarms",
      cwd = cwd,
      command = { BUILDR, "tui", "--cwd", cwd, "--view", "swarms" },
    })
  end,
})

rex.action({
  name = "buildr_rust_verify",
  title = "Buildr: Cloud Rust Verify (0 Local CPU)",
  args = {
    action = "string?",
    max_workers = "integer?",
    test_runner = "string?",
  },
  run = function(ctx, args)
    local cwd = (ctx and ctx.cwd) or "."
    local act = (args and args.action) or "verify"
    local workers = tostring((args and args.max_workers) or 4)
    local runner = (args and args.test_runner) or "auto"
    return rex.call("session.new_split", {
      session_id = ctx and ctx.session_id or nil,
      block_id = ctx and ctx.block_id or nil,
      direction = "right",
      ratio = 40,
      label = "Rust " .. act,
      cwd = cwd,
      keep_open = true,
      command = {
        BUILDR, "swarm", "run",
        "--cwd", cwd,
        "--action", act,
        "--max-workers", workers,
        "--test-runner", runner,
        "--sccache", "auto",
      },
    })
  end,
})

rex.action({
  name = "buildr_code_fanout",
  title = "Buildr: Fan Out Coding & Rust Swarm",
  args = {
    task = "string",
    preset = "string?",
    provider = "string?",
    execution_mode = "string?",
    inference = "string?",
    rust_verify_strategy = "string?",
    budget_usd = "number?",
  },
  run = function(ctx, args)
    local cwd = (ctx and ctx.cwd) or "."
    local cmd = {
      BUILDR, "swarm", "fanout",
      "--cwd", cwd,
      "--task", args.task,
      "--provider", (args and args.provider) or "agy",
      "--budget-usd", tostring((args and args.budget_usd) or 5),
    }
    if args and args.preset and args.preset ~= "" then
      table.insert(cmd, "--preset")
      table.insert(cmd, args.preset)
    end
    if args and args.execution_mode and args.execution_mode ~= "" then
      table.insert(cmd, "--execution-mode")
      table.insert(cmd, args.execution_mode)
    end
    if args and args.inference and args.inference ~= "" then
      table.insert(cmd, "--inference")
      table.insert(cmd, args.inference)
    end
    if args and args.rust_verify_strategy and args.rust_verify_strategy ~= "" then
      table.insert(cmd, "--rust-verify-strategy")
      table.insert(cmd, args.rust_verify_strategy)
    end
    return rex.call("session.new_split", {
      session_id = ctx and ctx.session_id or nil,
      block_id = ctx and ctx.block_id or nil,
      direction = "right",
      ratio = 40,
      label = "Swarm Fanout",
      cwd = cwd,
      keep_open = true,
      command = cmd,
    })
  end,
})

rex.action({
  name = "buildr_swarm_verify_patches",
  title = "Buildr: Verify Swarm Patches on sandbox-rust",
  args = {
    swarm_id = "string",
    action = "string?",
    test_runner = "string?",
  },
  run = function(ctx, args)
    local cwd = (ctx and ctx.cwd) or "."
    local act = (args and args.action) or "verify"
    local runner = (args and args.test_runner) or "auto"
    return rex.call("session.new_split", {
      session_id = ctx and ctx.session_id or nil,
      block_id = ctx and ctx.block_id or nil,
      direction = "right",
      ratio = 40,
      label = "Verify " .. string.sub(args.swarm_id, 1, 12),
      cwd = cwd,
      keep_open = true,
      command = {
        BUILDR, "swarm", "verify", args.swarm_id,
        "--action", act,
        "--test-runner", runner,
        "--sccache", "auto",
      },
    })
  end,
})

rex.action({
  name = "buildr_swarm_watch",
  title = "Buildr: Watch Cloud Swarm",
  args = {
    swarm_id = "string?",
  },
  run = function(ctx, args)
    local sid = args and args.swarm_id or ""
    if sid == "" then
      return rex.call("session.new_split", {
        session_id = ctx and ctx.session_id or nil,
        block_id = ctx and ctx.block_id or nil,
        direction = "right",
        ratio = 40,
        label = "Buildr Swarms",
        command = { BUILDR, "tui", "--view", "swarms" },
      })
    end
    return rex.call("session.new_split", {
      session_id = ctx and ctx.session_id or nil,
      block_id = ctx and ctx.block_id or nil,
      direction = "right",
      ratio = 40,
      label = "Swarm " .. string.sub(sid, 1, 12),
      keep_open = true,
      command = { BUILDR, "swarm", "watch", sid },
    })
  end,
})

rex.action({
  name = "buildr_swarm_report",
  title = "Buildr: Swarm Report & Diff Preview",
  args = {
    swarm_id = "string",
    diff = "boolean?",
  },
  run = function(ctx, args)
    local sid = args.swarm_id
    local cmd = (args and args.diff)
      and { BUILDR, "swarm", "patches", sid, "--check", "--diff" }
      or { BUILDR, "swarm", "report", sid, "--check-patches" }
    return rex.call("session.new_split", {
      session_id = ctx and ctx.session_id or nil,
      block_id = ctx and ctx.block_id or nil,
      direction = "right",
      ratio = 40,
      label = ((args and args.diff) and "Diff " or "Report ") .. string.sub(sid, 1, 12),
      keep_open = true,
      command = cmd,
    })
  end,
})

-- Optional keybindings (uncomment in ~/.config/rex/init.lua):
-- rex.bind("alt+shift+s", "buildr_swarms_dashboard")
-- rex.bind("alt+shift+r", "buildr_rust_verify")
