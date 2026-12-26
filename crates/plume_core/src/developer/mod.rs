pub mod qh;
mod session;
pub mod v1;

pub use session::{DeveloperSession, RequestType};

#[macro_export]
macro_rules! developer_endpoint {
    ($endpoint:expr) => {
        format!("https://developerservices2.apple.com/services{}", $endpoint)
    };
}

// Apple apis restrict certain characters in app names
pub fn strip_invalid_chars(s: &str) -> String {
    let name: String = s.chars().filter(|c| c.is_ascii_alphabetic()).collect();
    // 纯中文 / 数字的名字会被删空，苹果不收空名字（error 35）
    if name.is_empty() { "App".to_string() } else { name }
}

/// 注册设备用的名字：去掉表情和控制字符；没读到名字或删空了用 iPhone，苹果不收空名字（error 35）
pub fn device_display_name(s: &str) -> String {
    let name: String = s
        .chars()
        .filter(|c| c.is_alphanumeric() || " -_.,'’()（）".contains(*c))
        .collect();
    let name = name.trim();
    if name.chars().any(|c| c.is_alphanumeric()) { name.to_string() } else { "iPhone".to_string() }
}

#[cfg(test)]
mod tests {
    use super::{device_display_name, strip_invalid_chars};

    #[test]
    fn app_name_is_never_empty() {
        assert_eq!(strip_invalid_chars("GuoDuo 2"), "GuoDuo");
        assert_eq!(strip_invalid_chars("group.com.x"), "groupcomx");
        for s in ["", "抖多", "123", "😀"] {
            assert_eq!(strip_invalid_chars(s), "App");
        }
    }

    #[test]
    fn device_name_is_never_empty() {
        assert_eq!(device_display_name("小明的 iPhone"), "小明的 iPhone");
        assert_eq!(device_display_name("Tom’s iPhone (2)"), "Tom’s iPhone (2)");
        assert_eq!(device_display_name(" 手机😀\n"), "手机");
        for s in ["", "  ", "😀", "\u{0}", "..."] {
            assert_eq!(device_display_name(s), "iPhone");
        }
    }
}
