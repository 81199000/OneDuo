//! BER → DER：不少工具（Bouncy Castle、老版 Windows）导出的 p12 用不定长编码，
//! 还会把 OCTET STRING 拆成几段；der 库只收 DER，这里先规整一遍。

const MAX_DEPTH: usize = 64;

struct Header {
    tag_len: usize,
    header_len: usize,
    /// None = 不定长
    len: Option<usize>,
}

fn header(b: &[u8]) -> Option<Header> {
    let first = *b.first()?;
    let mut tag_len = 1;
    if first & 0x1f == 0x1f {
        while b.get(tag_len)? & 0x80 != 0 {
            tag_len += 1;
        }
        tag_len += 1;
    }
    let l = *b.get(tag_len)?;
    let start = tag_len + 1;
    match l {
        0x80 => Some(Header { tag_len, header_len: start, len: None }),
        0..=0x7f => Some(Header { tag_len, header_len: start, len: Some(l as usize) }),
        _ => {
            let n = (l & 0x7f) as usize;
            if n > 8 {
                return None;
            }
            let mut v: usize = 0;
            for x in b.get(start..start + n)? {
                v = v.checked_mul(256)?.checked_add(*x as usize)?;
            }
            Some(Header { tag_len, header_len: start + n, len: Some(v) })
        }
    }
}

fn push(out: &mut Vec<u8>, tag: &[u8], body: &[u8]) {
    out.extend_from_slice(tag);
    if body.len() < 0x80 {
        out.push(body.len() as u8);
    } else {
        let bytes = body.len().to_be_bytes();
        let skip = bytes.iter().take_while(|x| **x == 0).count();
        out.push(0x80 | (bytes.len() - skip) as u8);
        out.extend_from_slice(&bytes[skip..]);
    }
    out.extend_from_slice(body);
}

/// 转一个元素，返回它占的输入字节数
fn element(b: &[u8], out: &mut Vec<u8>, depth: usize) -> Option<usize> {
    if depth > MAX_DEPTH {
        return None;
    }
    let h = header(b)?;
    let tag = &b[..h.tag_len];
    let constructed = tag[0] & 0x20 != 0;
    if !constructed {
        let end = h.header_len.checked_add(h.len?)?;
        push(out, tag, b.get(h.header_len..end)?);
        return Some(end);
    }
    let mut body = Vec::new();
    // 分段字符串：各段内容直接拼起来。[0] 且子元素全是 OCTET STRING 的是 encryptedContent
    let mut kids: Vec<Vec<u8>> = Vec::new();
    let mut pos = h.header_len;
    let end = match h.len {
        Some(n) => {
            let end = pos.checked_add(n)?;
            if end > b.len() {
                return None;
            }
            while pos < end {
                let mut k = Vec::new();
                pos += element(&b[pos..end], &mut k, depth + 1)?;
                kids.push(k);
            }
            end
        }
        None => loop {
            if b.get(pos..pos + 2)? == [0, 0] {
                break pos + 2;
            }
            let mut k = Vec::new();
            pos += element(&b[pos..], &mut k, depth + 1)?;
            kids.push(k);
        },
    };
    let octets = |k: &Vec<u8>| -> Option<Vec<u8>> {
        let h = header(k)?;
        (k[0] == 0x04).then(|| k[h.header_len..].to_vec())
    };
    if tag == [0x24] {
        for k in &kids {
            body.extend(octets(k)?);
        }
        push(out, &[0x04], &body);
        return Some(end);
    }
    for k in &kids {
        body.extend_from_slice(k);
    }
    push(out, tag, &body);
    Some(end)
}

/// 拆出一个定长元素的各个子元素（含各自的头）
fn children(b: &[u8]) -> Option<Vec<Vec<u8>>> {
    let h = header(b)?;
    let mut v = Vec::new();
    let mut c = b.get(h.header_len..h.header_len.checked_add(h.len?)?)?;
    while !c.is_empty() {
        let k = header(c)?;
        let n = k.header_len.checked_add(k.len?)?;
        v.push(c.get(..n)?.to_vec());
        c = &c[n..];
    }
    Some(v)
}

/// PBES2 参数里 PBKDF2 的 prf 可以只写算法、省略 NULL，pkcs5 库只认带 NULL 的，这里补上。
/// 不是这种情况返回 None，按原样解析
pub fn fill_prf_null(b: &[u8]) -> Option<Vec<u8>> {
    let seq = |v: &[Vec<u8>]| {
        let mut out = Vec::new();
        push(&mut out, &[0x30], &v.concat());
        out
    };
    // SEQ { SEQ { pbkdf2, SEQ { salt, 次数, [密钥长度], prf SEQ { oid } } }, 加密算法 }
    let mut top = children(b)?;
    let mut kdf = children(top.first()?)?;
    let mut params = children(kdf.get(1)?)?;
    if params.len() < 3 || params.last()?[0] != 0x30 {
        return None;
    }
    let mut prf = children(params.last()?)?;
    if prf.len() != 1 || prf[0][0] != 0x06 {
        return None;
    }
    prf.push(vec![0x05, 0x00]);
    *params.last_mut()? = seq(&prf);
    kdf[1] = seq(&params);
    top[0] = seq(&kdf);
    Some(seq(&top))
}

/// EncryptedContentInfo 里的 [0] IMPLICIT OCTET STRING：分段时是 A0{04,04,…}，要并成一段 80
pub fn join_encrypted_content(b: &[u8]) -> Option<Vec<u8>> {
    // EncryptedData ::= SEQ { version, SEQ { oid, alg, [0] } , ... }
    let mut outer = children(b)?;
    let mut info = children(outer.get(1)?)?;
    let last = info.last()?.clone();
    if last[0] != 0xa0 {
        return None;
    }
    let mut data = Vec::new();
    for k in children(&last)? {
        if k[0] != 0x04 {
            return None;
        }
        data.extend_from_slice(&k[header(&k)?.header_len..]);
    }
    let mut x = Vec::new();
    push(&mut x, &[0x80], &data);
    *info.last_mut()? = x;
    let mut y = Vec::new();
    push(&mut y, &[0x30], &info.concat());
    outer[1] = y;
    let mut z = Vec::new();
    push(&mut z, &[0x30], &outer.concat());
    Some(z)
}

/// 规整成 DER。读不懂就返回 None，由调用方按原样解析并报原来的错。
/// 末尾多出来的字节（有的工具会补零）丢掉。
pub fn to_der(b: &[u8]) -> Option<Vec<u8>> {
    let mut out = Vec::with_capacity(b.len());
    element(b, &mut out, 0)?;
    Some(out)
}
