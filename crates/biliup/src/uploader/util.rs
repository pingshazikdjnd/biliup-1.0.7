use std::str::FromStr;
#[cfg(feature = "cli")]
use clap::ValueEnum;
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Serialize, Deserialize)]
#[cfg_attr(feature = "cli", derive(ValueEnum))]
pub enum SubmitOption {
    // Client,
    #[serde(alias = "app")]
    App,
    #[serde(alias = "web")]
    Web,
    #[serde(alias = "b-cut-android", alias = "bcut_android", alias = "bcutandroid")]
    BCutAndroid,
}

impl FromStr for SubmitOption {
    type Err = String;

    /// Parse a string into SubmitOption, compatible with both clap and manual parsing
    fn from_str(s: &str) -> Result<Self, Self::Err> {
        match s.trim().to_lowercase().as_str() {
            "app" => Ok(SubmitOption::App),
            "web" => Ok(SubmitOption::Web),
            "bcutandroid" | "b-cut-android" | "bcut_android" => Ok(SubmitOption::BCutAndroid),
            _ => Err(format!("Unknown submit option: {}", s)),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::SubmitOption;
    use std::str::FromStr;

    #[test]
    fn parse_submit_options() {
        assert!(matches!(
            SubmitOption::from_str("app").unwrap(),
            SubmitOption::App
        ));
        assert!(matches!(
            SubmitOption::from_str("web").unwrap(),
            SubmitOption::Web
        ));
        assert!(matches!(
            SubmitOption::from_str(" WEB ").unwrap(),
            SubmitOption::Web
        ));
        assert!(matches!(
            SubmitOption::from_str("b-cut-android").unwrap(),
            SubmitOption::BCutAndroid
        ));
        assert!(matches!(
            SubmitOption::from_str("bcut_android").unwrap(),
            SubmitOption::BCutAndroid
        ));
        assert!(SubmitOption::from_str("unknown").is_err());
    }

    #[test]
    fn deserialize_submit_options_case_variants() {
        assert!(matches!(
            serde_yaml::from_str::<SubmitOption>("web").unwrap(),
            SubmitOption::Web
        ));
        assert!(matches!(
            serde_yaml::from_str::<SubmitOption>("Web").unwrap(),
            SubmitOption::Web
        ));
        assert!(matches!(
            serde_yaml::from_str::<SubmitOption>("app").unwrap(),
            SubmitOption::App
        ));
        assert!(matches!(
            serde_yaml::from_str::<SubmitOption>("b-cut-android").unwrap(),
            SubmitOption::BCutAndroid
        ));
    }
}