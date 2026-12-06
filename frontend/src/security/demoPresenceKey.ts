/*
 * B1: the demo presence key (docs/briefs/s4-b1-presence.md, Build 5). The browser stand-in for Windows Hello signs with
 * it so the e2e can enrol, see the fingerprint and remove on the demo server. It is PUBLIC ON PURPOSE (its private half
 * is right here) and refused twice: the real collector refuses its fingerprint outside demo mode
 * (core/agents/presence.py), and the app's Rust side treats a collector that trusts it as a mismatch, in every build
 * (src-tauri/src/presence.rs). The same numbers are tests/presence_vectors.json's "demo" key (a pytest checks).
 */

/** SHA-256 of the key's SubjectPublicKeyInfo DER, lowercase hex. */
export const DEMO_PRESENCE_FINGERPRINT = "3d613af569529b78a9d5cd4bd0a27c27e104a2f545dbefa7078c27109e67662a";

/** The key's X.509 SubjectPublicKeyInfo DER, base64 (what an enrolment sends). */
export const DEMO_PRESENCE_SPKI_B64 =
  "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAwbUxv6sv7iMcDAq9YhriPdribXg8EpwFznZfevOmtIfYu/gB6lQ1sC7q" +
  "qhj/6YP/n1wK//5QL7jAJJVov77usKt9TNXEj21Ruo80dr6X7C4Gq/mPtSc3sdwHzzCPIwUV1e7dyfP2FE4CZuG0YXhhexLfJnXB" +
  "nODBEGS2eLyoU6Ojn9jay8U3yAUA+Z7EqEI0GZ1KyhiteaNQ9W1hzj3fMCjOGwPhaVb9sZ6//noLQRibpYmcP8dC+ROibFrKpyGs" +
  "Ae9pkMm2WCQrSTwtW2nRdHkiPr8ip04iiu1FNFTjNtRQXZV3HBoSh0E37e8HHzzdcenjNy9/epGHHGL3B2KMgQIDAQAB";

/** The private key as a JWK (RSASSA-PKCS1-v1_5 with SHA-256 in WebCrypto). */
export const DEMO_PRESENCE_JWK: JsonWebKey = {
  kty: "RSA",
  e: "AQAB",
  n:
    "wbUxv6sv7iMcDAq9YhriPdribXg8EpwFznZfevOmtIfYu_gB6lQ1sC7qqhj_6YP_n1wK__5QL7jAJJVov77usKt9TNXEj21Ruo80" +
    "dr6X7C4Gq_mPtSc3sdwHzzCPIwUV1e7dyfP2FE4CZuG0YXhhexLfJnXBnODBEGS2eLyoU6Ojn9jay8U3yAUA-Z7EqEI0GZ1Kyhit" +
    "eaNQ9W1hzj3fMCjOGwPhaVb9sZ6__noLQRibpYmcP8dC-ROibFrKpyGsAe9pkMm2WCQrSTwtW2nRdHkiPr8ip04iiu1FNFTjNtRQ" +
    "XZV3HBoSh0E37e8HHzzdcenjNy9_epGHHGL3B2KMgQ",
  d:
    "vM3lbZJnp08lWT9mlCbr-apNJLIaq3DT4AdUzTyLck8umxgClen6Yn14UM8JMQxtrWBDgHzan4kODxpp_OsXL7AW8zsw2TOOg65t" +
    "Tog7AANkkV8wCTvudzeljPchrNqaC-lE2EEny2a1xJ2d-ZsiOJmOU6hXTJds1pOznz8TOmEEyQorBpjMJWODnG7eQ7BD3PzgyIch" +
    "5qLfrI2BX2Zr5gqCtSaETSGirJKbmWBxzQN2_YDIwDypOcgKkccRuqU6-iM3TMarWzVNkBfPVPKrw8dlDs3mqbNvEBx6th98ZBbI" +
    "48QTX3omj1Yip_IfHH2U3wQcwr-zQT0c-3B2IztaAQ",
  p:
    "6gc5IoOIt0K0ujEYfwK17uvBTsgo8VUw3kXH7yjKO3GcpvDoT0oFjE-N8QrK-Rgm0KglGHb3-ncfu-Lm2YjiDBs1T1IjiJWh9C-5" +
    "ubeY4lrqCjbSw9B-qp8Jw-R5-duK5urBz3xWfGDqozK8FgRHqQdvCpou1ubBAD9R3GXABLE",
  q:
    "0-TireIfVNpPGCBm8AJaz0scs2Af1TkdiGr3deF-uDSaVkeXS_10LpEeQ-9Y8SnH8fTLC5M-9ldavkC7UeVR9w_cUGFEanXCfJYm" +
    "UYH_6qxxO81mYZT49-9u62pw5j-UzLk8tNvtuQKgmiQn7LHHT9NnaPT-Ec5lke4wjsQYONE",
  dp:
    "GGoafsxEFgJCgm4exRlOS5eSuhpNkye1CmszOXMC7gKjOhNF2Qe63nFqOGxM0oG_guMXw56driaBTAOW27jZBDROcnD6PgSGOchE" +
    "0ughbfPYGKqxgDYfEMO4rBQI2ZUav45cG74384_UyqO_VXiq1SpuXifJnSfDmLgCXUDMMHE",
  dq:
    "cnSIHPSvh94EKzwVXj9nXeFst1eM2lfno_BjisEq-cUwOLqi9uEJCL5KYte-a0XuQru_kZkPwXCeC3ZbuHjuNU3T63cexYKmczWH" +
    "rS9TVSegYnUogD0_3mzutSrhoP1nGs5UBD1nwy-wIJK3HhtJVc0TZpYvRt797j2C7RrvGoE",
  qi:
    "vr4jaRcRN-C-FwJpa_aDH8_yKzlJ5iotwHk5XwDIJYtWIR5GbQejRApBraqzl9n2LUWQS5G64CZ7neWSNvKcLORHg80ns7oXPDHy" +
    "fXGrJWFCUXox7o1H94hTseip3bGTa7v9h-40WWwXqK7K3BTbgD6oxPECT1xQYpWV8wBNaKM",
};
