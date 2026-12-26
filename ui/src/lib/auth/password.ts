// Mirrors the server's minimum (AUTH_PASSWORD_VALIDATORS), which also refuses
// common, all-digit and account-like passwords.
export const MIN_PASSWORD_LENGTH = 12

export const PASSWORD_HINT = `At least ${MIN_PASSWORD_LENGTH} characters. A few random words work well.`
