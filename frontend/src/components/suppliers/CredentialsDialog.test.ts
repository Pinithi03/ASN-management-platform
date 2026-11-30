import { describe, expect, it } from "vitest";
import { loginEmailText } from "./CredentialsDialog";

describe("supplier login email text", () => {
  const login = {
    name: "Hayleys Fabric PLC",
    supplier_code: "0000001122",
    email: "orders@hayleys.com",
    temporary_password: "Ab3$xY9!kLm2Qr7#",
  };

  it("contains the username, password and first-login note", () => {
    const text = loginEmailText(login);
    expect(text).toContain("Dear Hayleys Fabric PLC,");
    expect(text).toContain("Username: 0000001122");
    expect(text).toContain("Temporary password: Ab3$xY9!kLm2Qr7#");
    expect(text).toContain("choose your own password");
  });

  it("uses the Keycloak username when the server returns one", () => {
    expect(loginEmailText({ ...login, supplier_code: "ABC1", username: "abc1" })).toContain("Username: abc1");
    expect(loginEmailText({ ...login, supplier_code: "ABC1" })).toContain("Username: abc1");
  });
});
