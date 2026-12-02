# Main model for the thesis numbers (PROTOCOL.md §8), same data as harness/analyze.py.
#   install.packages(c("lme4", "readr"))
#   Rscript research/analysis/glmm.R            (from the StudyFlow root)
suppressPackageStartupMessages({ library(lme4); library(readr) })

d <- read_csv("research/analysis/outcomes.csv", show_col_types = FALSE)
d$suite <- paste(d$run_id, d$suite_id, sep = "/")

fit_report <- function(data, label, formula) {
  data <- data[!is.na(data$detected), ]
  cat("\n==", label, "== rows:", nrow(data), "\n")
  if (length(unique(data$S)) < 2 || length(unique(data$P)) < 2) { cat("not estimable yet\n"); return(invisible()) }
  m <- glmer(formula, data = data, family = binomial,
             control = glmerControl(optimizer = "bobyqa", optCtrl = list(maxfun = 2e5)))
  ci <- confint(m, parm = "beta_", method = "Wald")
  print(round(exp(cbind(OR = fixef(m), ci)), 3))
  print(VarCorr(m))
}

f_main <- detected ~ S * P + (1 | goal_id) + (1 | suite) + (1 | fault_id)
primary <- d[d$primary_analysis %in% c(TRUE, "True"), ]
fit_report(primary, "main: primary faults", f_main)
fit_report(primary[!(primary$stage1_label %in% "flaky"), ], "sensitivity: without flaky", f_main)
fit_report(d, "sensitivity: all faults", f_main)
