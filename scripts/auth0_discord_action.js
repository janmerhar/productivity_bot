// The Discord sign-in screen must explain that Personal tasks are shared with ChatGPT.
exports.onExecutePostLogin = async (event, api) => {
  const { MCP_CLIENT_ID, MCP_AUDIENCE, DISCORD_CONNECTION } = event.secrets;
  if (!MCP_CLIENT_ID || !MCP_AUDIENCE || !DISCORD_CONNECTION ||
      event.client.client_id !== MCP_CLIENT_ID || event.resource_server?.identifier !== MCP_AUDIENCE) return;
  const identities = (event.user.identities || []).filter(identity => identity.connection === DISCORD_CONNECTION);
  const id = identities.length === 1 ? identities[0].user_id : null;
  if (event.connection.name !== DISCORD_CONNECTION || typeof id !== "string" ||
      !/^[1-9][0-9]{0,18}$/.test(id) || BigInt(id) > 9223372036854775807n) {
    api.access.deny("Sign in using the approved Discord connection to share your personal tasks.");
    return;
  }
  api.accessToken.setCustomClaim(MCP_AUDIENCE.replace(/\/mcp\/?$/, "") + "/discord_user_id", id);
};
