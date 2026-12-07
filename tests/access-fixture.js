import { exportJWK, generateKeyPair, SignJWT } from "jose";

export const issuer = "https://dropbox-fixture.cloudflareaccess.com";
export const audience = "synthetic-dropbox-audience";
export const serviceClientId = "abcdef0123456789abcdef0123456789.access";

export async function accessFixture() {
  const { privateKey, publicKey } = await generateKeyPair("RS256");
  const keys = [
    { ...(await exportJWK(publicKey)), kid: "dropbox-fixture", alg: "RS256" },
  ];
  const sign = (claims = {}) =>
    new SignJWT({
      type: "app",
      sub: "fixture-user",
      iat: Math.floor(Date.now() / 1000),
      ...claims,
    })
      .setProtectedHeader({ alg: "RS256", kid: "dropbox-fixture" })
      .setIssuer(claims.iss ?? issuer)
      .setAudience(claims.aud ?? audience)
      .setExpirationTime(claims.exp ?? "10m")
      .sign(privateKey);
  const signService = (claims = {}) =>
    sign({ sub: "", common_name: serviceClientId, ...claims });
  return { keys, sign, signService };
}
