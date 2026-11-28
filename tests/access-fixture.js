import { exportJWK, generateKeyPair, SignJWT } from "jose";

export const issuer = "https://dropbox-fixture.cloudflareaccess.com";
export const audience = "synthetic-dropbox-audience";

export async function accessFixture() {
  const { privateKey, publicKey } = await generateKeyPair("RS256");
  const keys = [{ ...await exportJWK(publicKey), kid: "dropbox-fixture", alg: "RS256" }];
  const sign = (claims = {}) =>
    new SignJWT({ type: "app", ...claims })
      .setProtectedHeader({ alg: "RS256", kid: "dropbox-fixture" })
      .setIssuer(claims.iss ?? issuer)
      .setAudience(claims.aud ?? audience)
      .setSubject(claims.sub ?? "fixture-user")
      .setIssuedAt()
      .setExpirationTime(claims.exp ?? "10m")
      .sign(privateKey);
  return { keys, sign };
}
