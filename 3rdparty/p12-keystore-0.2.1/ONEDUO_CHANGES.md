# 一键签对 p12-keystore 0.2.1 的改动

上游：https://crates.io/crates/p12-keystore （MIT / Apache-2.0）。只改读取，写出不变。

- `ber.rs`：BER（不定长、分段 OCTET STRING）先转成 DER 再解析
- PBES2 的 PBKDF2 参数里 prf 省略 NULL 时先补上再解析
- PBES1 补 RC2-128、双倍长 3DES、RC4-128 / RC4-40
- 完整性校验补 SHA-224 / 384 / 512
- 私钥或证书缺 localKeyID 时，单私钥的文件按公钥配对；支持未加密的私钥袋
