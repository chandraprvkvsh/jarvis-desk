# Security policy

Jarvis Desk presses keys, clicks and types on your computer from spoken commands, so a bug can have real effects.
Please report security-sensitive problems privately.

## How to report

Use GitHub's private vulnerability reporting (the "Report a vulnerability" option on the repository's
Security tab). Do not open a public issue or pull request, and do not post
exploit details anywhere public, until a fix is available.

A useful report says what you did, what you expected, what happened, the platform (macOS or Linux, X11 or Wayland),
and the version or commit. Do not include real secrets, tokens or personal data in it.

## What is in scope

- The key and chord gates: which chords are refused, which need a spoken confirmation, and the terminal key rules.
- Return handling: a Return that reaches a terminal, a chat app or a form it should not.
- The confirmation flow: codes, expiry, answers that confirm the wrong thing, or confirmation without the wake word.
- Typing guards: dictation into password fields, sensitive apps or the wrong window.
- Model pinning and speech-model downloads: anything that lets an unpinned or tampered model be loaded.
- Subprocess calls: argument injection, shell interpretation, or unescaped values in a command line or generated file.
- Untrusted text (page titles, window names, screen labels) steering the assistant into an action.

## What is out of scope

- Problems that need an attacker who already controls your account or has physical access to the unlocked machine.
- The behaviour of the language model or speech model you configure, apart from how this project constrains it.
- Findings in third-party packages (report those upstream).

## What to expect

This is a small project. There is no service level: reports are read and handled as time allows, and fixes are
released when they are ready.
