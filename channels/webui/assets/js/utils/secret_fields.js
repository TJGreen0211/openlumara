// settings whose title names a secret (Password, Api Key, Access Token, Client Secret...)
// are masked in the settings form until revealed. whole words only, so "Max Output
// Tokens" or "Mention Keywords" aren't caught. this only hides the value on screen
const SECRET_FIELD_TITLE = /\b(password|passwd|passphrase|secret|token|key)\b/i;

function isSecretField(setting) {
    return setting?.type === 'api_key' || SECRET_FIELD_TITLE.test(setting?.title || '');
}
